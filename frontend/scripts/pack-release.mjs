#!/usr/bin/env node
/**
 * 自建发布打包脚本（核对范围仅限本项目自建发布物）。
 *
 * 行为约定：
 * - 用 esbuild 压缩信息源管理模块入口与同版本的第二个资源入口；
 * - sourcemap 只写入 private/maps/（sourcesContent 内含原始源码），
 *   公开目录中的脚本既没有 //# sourceMappingURL 注释，也没有内联映射；
 * - 通过 --banner-lines 注入版头注释行数，让“同一调用点”在两个发布版本
 *   中落在不同的源码行号上；
 * - 生成 release-manifest.json 供后端登记私有归档；
 * - --with-orphan-map 用于发布验收：模拟“脚本没有映射注释、目录里却留有
 *   映射文件”的情形（映射文件只进公开树，脚本仍不带注释）。
 *
 * 用法：
 *   node scripts/pack-release.mjs --version 2026.12.08-v1 --banner-lines 1
 *   node scripts/pack-release.mjs --version 2026.12.08-v2 --banner-lines 4
 */
import { mkdir, readFile, writeFile, rm, copyFile } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import crypto from 'node:crypto'

import { transform } from 'esbuild'

const here = path.dirname(fileURLToPath(import.meta.url))
const frontendRoot = path.resolve(here, '..')
const SRC_DIR = path.join(frontendRoot, 'release-src')

function parseArgs(argv) {
  const args = { bannerLines: 1, withOrphanMap: false }
  for (let i = 2; i < argv.length; i += 1) {
    const flag = argv[i]
    const next = argv[i + 1]
    if (flag === '--version') args.version = next
    else if (flag === '--release-id') args.releaseId = next
    else if (flag === '--out') args.out = next
    else if (flag === '--banner-lines') args.bannerLines = Number(next)
    else if (flag === '--with-orphan-map') args.withOrphanMap = true
  }
  if (!args.version) throw new Error('必须通过 --version 指定发布版本')
  if (!Number.isInteger(args.bannerLines) || args.bannerLines < 0) {
    throw new Error('--banner-lines 必须是非负整数')
  }
  return args
}

const ENTRIES = [
  { entry: 'source-workbench.js', publicPath: 'assets/source-workbench.js' },
  { entry: 'vendor-entry.js', publicPath: 'assets/vendor-entry.js' },
]

function sha256(text) {
  return crypto.createHash('sha256').update(text, 'utf8').digest('hex')
}

function stripMapComment(code) {
  return code
    .split('\n')
    .filter((line) => !line.trim().startsWith('//# sourceMappingURL=') && !line.trim().startsWith('/*# sourceMappingURL='))
    .join('\n')
}

async function buildEntry({ entry, publicPath }, bannerLines) {
  const sourcePath = path.join(SRC_DIR, entry)
  const originalSource = await readFile(sourcePath, 'utf8')
  // 版头是真实的模块级声明（而非会被压缩器删除的纯注释）：
  // 1) 压缩后仍保留，使两个版本的公开产物摘要不同；
  // 2) 在源码映射里把原始调用点整体下移 bannerLines 行；
  // 3) sourcefile 仍记为入口文件名，映射回的仍是该发布版的入口源码。
  const banner = Array.from(
    { length: bannerLines },
    (_, i) => `const releaseBannerLine${i + 1} = ${i + 1}`,
  ).join('\n')
  const versionedSource = banner ? `${banner}\n${originalSource}` : originalSource

  const result = await transform(versionedSource, {
    minify: true,
    format: 'esm',
    sourcemap: true,
    sourcefile: entry,
    sourcesContent: true,
    loader: 'js',
  })

  const publicCode = stripMapComment(result.code)
  if (publicCode.includes('sourceMappingURL=')) {
    throw new Error(`${entry} 公开产物中仍包含 sourceMappingURL，拒绝发布`)
  }
  if (publicCode.includes('sourceMappingURL=data:')) {
    throw new Error(`${entry} 公开产物中包含内联映射，拒绝发布`)
  }
  if (!result.map) throw new Error(`${entry} 未生成私有映射`)

  const mapObject = JSON.parse(result.map)
  if (!Array.isArray(mapObject.sourcesContent) || !mapObject.sourcesContent.length) {
    throw new Error(`${entry} 私有映射缺少 sourcesContent，无法支撑内部定位`)
  }
  const mapName = path.basename(publicPath) + '.map'
  return {
    entry,
    publicPath,
    publicCode,
    mapName,
    mapText: JSON.stringify(mapObject),
    sourceSha: sha256(originalSource),
    publicSha: sha256(publicCode),
  }
}

async function main() {
  const args = parseArgs(process.argv)
  const releaseId = args.releaseId || `rel-${args.version.replace(/[^0-9A-Za-z]+/g, '-')}`
  const outDir = path.resolve(
    args.out || path.join(frontendRoot, 'runtime', 'releases', releaseId),
  )
  if (existsSync(outDir)) await rm(outDir, { recursive: true, force: true })

  const publicDir = path.join(outDir, 'public')
  const mapsDir = path.join(outDir, 'private', 'maps')
  await mkdir(publicDir, { recursive: true })
  await mkdir(path.join(publicDir, 'assets'), { recursive: true })
  await mkdir(mapsDir, { recursive: true })

  const assets = []
  for (const entry of ENTRIES) {
    const built = await buildEntry(entry, args.bannerLines)
    await writeFile(path.join(publicDir, built.publicPath), built.publicCode, 'utf8')
    await writeFile(path.join(mapsDir, built.mapName), built.mapText, 'utf8')
    assets.push({
      entry: built.entry,
      public_path: built.publicPath,
      sha256: built.publicSha,
      source_sha256: built.sourceSha,
      map_path: built.mapName,
    })
    if (args.withOrphanMap) {
      // 验收场景：映射文件遗留在公开目录，但脚本本身没有映射注释。
      await copyFile(
        path.join(mapsDir, built.mapName),
        path.join(publicDir, 'assets', built.mapName),
      )
    }
  }

  // 无框架、无映射的公开错误上报器（原样复制，不压缩、不生成映射）。
  const reporterSource = await readFile(path.join(SRC_DIR, 'error-reporter.js'), 'utf8')
  await mkdir(path.join(publicDir, 'shared'), { recursive: true })
  await writeFile(path.join(publicDir, 'shared', 'error-reporter.js'), reporterSource, 'utf8')
  assets.push({
    entry: 'error-reporter.js',
    public_path: 'shared/error-reporter.js',
    sha256: sha256(reporterSource),
    source_sha256: sha256(reporterSource),
    map_path: null,
  })

  const indexHtml = [
    '<!doctype html>',
    '<html lang="zh-CN"><head><meta charset="utf-8">',
    `<title>信息源管理发布 ${args.version}</title></head><body>`,
    '<main data-module="source"></main>',
    '<script src="./shared/error-reporter.js"></script>',
    ...ENTRIES.map((item) => `<script type="module" src="./${item.publicPath}"></script>`),
    '</body></html>',
    '',
  ].join('\n')
  await writeFile(path.join(publicDir, 'index.html'), indexHtml, 'utf8')
  assets.push({
    entry: 'index.html',
    public_path: 'index.html',
    sha256: sha256(indexHtml),
    source_sha256: null,
    map_path: null,
  })

  const manifest = {
    release_id: releaseId,
    version: args.version,
    banner_lines: args.bannerLines,
    created_at: new Date().toISOString(),
    assets,
  }
  await writeFile(
    path.join(outDir, 'release-manifest.json'),
    JSON.stringify(manifest, null, 2),
    'utf8',
  )

  process.stdout.write(
    JSON.stringify(
      {
        ok: true,
        release_id: releaseId,
        version: args.version,
        staging_dir: outDir,
        entry_count: ENTRIES.length,
        orphan_map: args.withOrphanMap,
        manifest_href: pathToFileURL(path.join(outDir, 'release-manifest.json')).href,
      },
      null,
      2,
    ) + '\n',
  )
}

main().catch((error) => {
  process.stderr.write(`打包失败：${error.message}\n`)
  process.exit(1)
})

// 信息源管理模块的发布期源码：调用点带有唯一标记，
// 打包后可凭标记在压缩脚本中定位列，再经私有映射反查回本文件与行号。
import { renderModuleCall } from './lib/source-lib.js'

const SOURCE_MODULE_TAG = 'SOURCE_MODULE_CALLSITE'

/**
 * 渲染信息源管理工作台，并记录一个可被故障定位验证的业务调用点。
 * 注意：本函数体内的调用行就是验收时反查源码行号的锚点，
 * 不同发布版本通过打包脚本注入不同行数的版头，使该行行号发生变化。
 */
export function mountSourceWorkbench() {
  const anchor = document.querySelector('[data-module="source"]')
  if (!anchor) return null
  return renderModuleCall('信息源管理', SOURCE_MODULE_TAG)
}

mountSourceWorkbench()

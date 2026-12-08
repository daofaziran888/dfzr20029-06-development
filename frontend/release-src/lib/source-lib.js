// 信息源管理共享库：两个发布入口都会打到它，用于区分同一版本的不同资源。
const SOURCE_LIB_TAG = 'SOURCE_LIB_CALLSITE'

export function renderModuleCall(moduleName, tag) {
  return {
    module: moduleName,
    // 该调用点在 vendor 入口中也会出现，但压缩后属于另一个资源文件。
    marker: `__${SOURCE_LIB_TAG}__`,
    tag,
    at: Date.now(),
  }
}

// 同版本的第二个资源入口：与信息源工作台共用私有库，但发布为独立文件，
// 用于验证私有定位能够区分同一版本里的不同资源。
import { renderModuleCall } from './lib/source-lib.js'

const VENDOR_TAG = 'SOURCE_VENDOR_ENTRY'

export function mountVendorEntry() {
  return renderModuleCall('vendor-bundle', VENDOR_TAG)
}

mountVendorEntry()

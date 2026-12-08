// 公开错误上报器：不依赖任何框架，随发布脚本进入公开目录。
// 只把浏览器实际出错的资源 URL、行列与消息送到私有故障定位接口，
// 不读取也不引用任何 source map。
(function installErrorReporter() {
  if (typeof window === 'undefined' || !window.fetch) return
  var endpoint = window.SOURCE_LOCATE_ENDPOINT || '/api/source-locate/incidents'
  window.addEventListener('error', function (event) {
    var target = event.filename
    if (!target) return
    var payload = {
      public_url: target,
      resource_path: new URL(target, window.location.href).pathname,
      line: event.lineno || 1,
      column: event.colno || 0,
      message: event.message || '',
    }
    try {
      fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      }).catch(function () { /* 上报失败不影响页面 */ })
    } catch (err) {
      /* 上报器自身异常不得影响业务页面 */
    }
  })
})()

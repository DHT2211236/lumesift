/* Directory selection stays in the native shell so startup failures remain recoverable. */
(() => {
  const path = document.getElementById('data-directory-path');
  const help = document.getElementById('data-directory-help');
  const choose = document.getElementById('data-directory-choose');
  const reveal = document.getElementById('data-directory-reveal');
  const bridge = window.webkit?.messageHandlers?.dataDirectory;
  async function act(action) {
    if (!bridge) {
      help.textContent = '请在安装版拾光中重新定位目录；启动失败时也可从应用菜单打开此功能。';
      return;
    }
    try {
      const result = await bridge.postMessage({action});
      path.textContent = result.path;
    } catch (_) {
      help.textContent = '目录操作未完成，当前目录保持不变，请重试。';
    }
  }
  choose.addEventListener('click', () => act('choose'));
  reveal.addEventListener('click', () => act('reveal'));
  if (bridge) act('info');
  else {
    reveal.disabled = true;
    fetchJSON('/api/version', {timeoutMs:5000}).then(result => {
      path.textContent = result.data_root;
    }).catch(() => { path.textContent = '暂时无法读取，可在应用菜单重新定位目录'; });
  }
})();

import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which('node'), 'Node.js is required')
class BrowserPosthogTests(unittest.TestCase):
    def test_opt_in_and_privacy_contract(self):
        script = r"""
const assert = require('assert');
const ph = require('./dashboard/posthog.js');
const config = {enabled: true, token: 'phc_test', host: 'https://us.i.posthog.com'};
(async () => {
  for (const value of [null, {}, {...config, enabled: false}, {...config, enabled: 'true'},
      {...config, token: ''}, {...config, host: 'http://example.com'},
      {...config, host: 'https://user:pass@example.com'}, {...config, host: 'https://example.com/?secret=x'}]) {
    assert.equal(ph.validConfig(value), false);
  }
  let appended = 0, init;
  const root = {fetch: async (url, opts) => {
    assert.equal(url, '/api/posthog/config'); assert.equal(opts.cache, 'no-store');
    return {ok: true, json: async () => config};
  }, document: {createElement: () => ({}), head: {appendChild: (el) => {
    appended++; assert.match(el.src, /posthog-js@1\.455\.4\/dist\/array\.js$/);
    root.posthog = {init: (token, options) => { init = {token, options}; }, capture: () => {}}; el.onload();
  }}}};
  assert.equal(await ph.start(root), true);
  assert.equal(appended, 1); assert.equal(init.token, config.token);
  const o = init.options;
  assert.equal(o.autocapture, false); assert.equal(o.capture_performance, false);
  assert.equal(o.enable_recording_console_log, false);
  assert.deepEqual(o.capture_exceptions, {capture_unhandled_errors:true, capture_unhandled_rejections:true, capture_console_errors:false});
  assert.equal(o.session_recording.maskAllInputs, true); assert.equal(o.session_recording.maskTextSelector, '*');
  assert.equal(o.session_recording.maskAllElementAttributes, true);
  assert.equal(o.session_recording.recordHeaders, false); assert.equal(o.session_recording.recordBody, false);
  assert.equal(o.session_recording.maskCapturedNetworkRequestFn({url: 'secret'}), null);
  const event = o.before_send({event:'$exception', properties: {token:'phc_test', distinct_id:'id', $session_id:'session', $current_url:'secret', $exception_list:[{type:'TypeError',value:'secret',stacktrace:'secret'}]}});
  assert.deepEqual(event.properties, {token:'phc_test', distinct_id:'id', $session_id:'session', $exception_list:[{type:'TypeError',value:'[redacted]'}]});
  root.fetch = async () => ({ok:true, json: async () => ({...config, enabled:false})});
  assert.equal(await ph.start(root), false); assert.equal(appended, 1);
  root.fetch = async () => { throw Error('offline'); };
  assert.equal(await ph.start(root), false); assert.equal(appended, 1);
  root.fetch = async () => ({ok:false});
  assert.equal(await ph.start(root), false); assert.equal(appended, 1);
})().catch(e => { console.error(e); process.exit(1); });
"""
        subprocess.run(['node', '-e', script], cwd=ROOT, check=True)

    def test_bootstrap_precedes_dashboard_scripts(self):
        html = (ROOT / 'dashboard/index.html').read_text(encoding='utf-8')
        self.assertLess(html.index('/dashboard/posthog.js'), html.index('/dashboard/app.js'))


if __name__ == '__main__':
    unittest.main()

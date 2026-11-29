/* Dev-only browser telemetry. The server controls the opt-in via /api/posthog/config. */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root && root.document) api.start(root).catch(() => {});
})(typeof window !== 'undefined' ? window : null, function () {
  'use strict';

  const SDK_URL = 'https://cdn.jsdelivr.net/npm/posthog-js@1.455.4/dist/array.js';

  function validConfig(config) {
    if (!config || config.enabled !== true || typeof config.token !== 'string' || !/^phc_[A-Za-z0-9_]+$/.test(config.token)) return false;
    if (typeof config.host !== 'string') return false;
    try {
      const url = new URL(config.host);
      return url.protocol === 'https:' && !!url.hostname && !url.username && !url.password &&
        (url.pathname === '/' || url.pathname === '') && !url.search && !url.hash;
    } catch (_) { return false; }
  }

  function sanitizeEvent(event) {
    if (!event || event.event !== '$exception') return event;
    // Exception messages and stacks can contain submitted data or URLs. Keep only
    // standard error classes, with no raw message, stack, or event context.
    const list = event.properties && event.properties.$exception_list;
    const allowed = /^(Error|TypeError|ReferenceError|SyntaxError|RangeError|URIError|EvalError|AggregateError)$/;
    const safe = Array.isArray(list) ? list.map(item => ({
      type: item && allowed.test(item.type) ? item.type : 'Error',
      value: '[redacted]',
    })) : [{ type: 'Error', value: '[redacted]' }];
    const properties = event.properties || {};
    const retained = {};
    for (const key of ['token', 'distinct_id', '$session_id', '$window_id', '$lib', '$lib_version']) {
      if (properties[key] !== undefined) retained[key] = properties[key];
    }
    retained.$exception_list = safe;
    event.properties = retained;
    return event;
  }

  function options(host) {
    return {
      api_host: host.replace(/\/$/, ''),
      strict_script_versioning: true,
      autocapture: false,
      capture_pageview: false,
      capture_pageleave: false,
      property_denylist: ['$current_url', '$pathname', '$host', '$referrer', '$referring_domain', '$ip'],
      disable_surveys: true,
      disable_conversations: true,
      disable_product_tours: true,
      capture_performance: false,
      enable_recording_console_log: false,
      disable_session_recording: false,
      capture_exceptions: { capture_unhandled_errors: true, capture_unhandled_rejections: true, capture_console_errors: false },
      session_recording: {
        maskAllInputs: true,
        maskTextSelector: '*',
        maskAllElementAttributes: true,
        blockSelector: 'img, video, audio, canvas, iframe, svg',
        recordHeaders: false,
        recordBody: false,
        maskCapturedNetworkRequestFn: () => null,
      },
      before_send: sanitizeEvent,
    };
  }

  async function start(root) {
    let config;
    try {
      const response = await root.fetch('/api/posthog/config', { cache: 'no-store', credentials: 'same-origin' });
      if (!response.ok) return false;
      config = await response.json();
    } catch (_) { return false; }
    if (!validConfig(config)) return false;
    return new Promise(resolve => {
      const script = root.document.createElement('script');
      script.src = SDK_URL;
      script.async = true;
      script.crossOrigin = 'anonymous';
      script.onerror = () => resolve(false);
      script.onload = () => {
        try {
          if (!root.posthog || typeof root.posthog.init !== 'function') return resolve(false);
          root.posthog.init(config.token, options(config.host));
          root.posthog.capture('dev_dashboard_loaded', { $geoip_disable: true });
          resolve(true);
        } catch (_) { resolve(false); }
      };
      root.document.head.appendChild(script);
    });
  }

  return { start, validConfig, options, sanitizeEvent };
});

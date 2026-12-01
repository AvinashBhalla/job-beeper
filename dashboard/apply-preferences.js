/* Apply from All Jobs. Call open() synchronously from the trusted click handler. */
(function () {
  'use strict';
  const fields = ['target_roles', 'locations', 'skills', 'skills_must_match', 'candidate_experience_years', 'min_experience_years', 'max_experience_years', 'match_threshold', 'title_exclude', 'excluded_role_terms', 'remote_only', 'remote_worldwide', 'work_mode_locations', 'hybrid_includes_onsite_locations', 'hybrid_excluded_onsite_locations', 'work_modes', 'max_age_hours'];
  const worldwide = 'Anywhere in the World';
  const key = value => String(value || '').trim().toLocaleLowerCase();
  const list = value => Array.isArray(value) ? value.filter(x => typeof x === 'string' && x.trim()) : [];
  const has = (values, value) => values.some(item => key(item) === key(value));
  const add = (values, value) => has(values, value) ? values.slice() : [...values, value];
  const modeOf = value => ({remote: 'Remote', hybrid: 'Hybrid', 'on-site': 'On-site', onsite: 'On-site', on_site: 'On-site'})[key(value)] || '';

  function proposals(job, prefs) {
    const changes = [];
    const category = String(job.role_category || '').trim();
    if (category && key(category) !== 'other' && !has(list(prefs.target_roles), category)) {
      changes.push({ label: `Add job category: ${category}`, apply(p) { p.target_roles = add(list(p.target_roles), category); } });
    }
    const mode = modeOf(job.work_mode || job.source_details?.workplace_type);
    const location = String(job.location || job.jd_location || '').trim();
    const usableLocation = location && !/^(location not specified|not specified|unknown|remote)$/i.test(location) && location.length <= 120;
    const modes = list(prefs.work_modes);
    const configured = prefs.work_mode_locations && Object.keys(prefs.work_mode_locations).length > 0;
    const scopes = configured ? prefs.work_mode_locations : Object.fromEntries(modes.map(m => [m, key(m) === 'remote' && prefs.remote_worldwide ? [worldwide] : list(prefs.locations)]));
    const scope = list(scopes[mode]);
    if (mode && usableLocation && (!has(modes, mode) || (scope.length && !has(scope, worldwide) && !has(scope, location)))) {
      changes.push({ label: `Add ${location} for ${mode} jobs`, apply(p) {
        const oldModes = list(p.work_modes);
        const current = p.work_mode_locations && Object.keys(p.work_mode_locations).length ? p.work_mode_locations : Object.fromEntries(oldModes.map(m => [m, key(m) === 'remote' && p.remote_worldwide ? [worldwide] : list(p.locations)]));
        const next = Object.fromEntries(['Remote', 'Hybrid', 'On-site'].map(m => [m, list(current[m])]));
        // Legacy empty location scopes mean unrestricted; preserve that meaning.
        oldModes.forEach(m => { if (!next[m].length) next[m] = [worldwide]; });
        p.work_modes = add(oldModes, mode);
        if (!has(next[mode], worldwide)) next[mode] = add(next[mode], location);
        p.work_mode_locations = next;
        if (p.hybrid_includes_onsite_locations && mode === 'On-site' && !has(next.Hybrid, worldwide) && !has(list(p.hybrid_excluded_onsite_locations), location)) next.Hybrid = add(next.Hybrid, location);
        if (mode === 'Hybrid') p.hybrid_excluded_onsite_locations = list(p.hybrid_excluded_onsite_locations).filter(x => key(x) !== key(location));
        p.remote_only = p.work_modes.length === 1 && p.work_modes[0] === 'Remote';
        p.remote_worldwide = has(p.work_modes, 'Remote') && has(next.Remote, worldwide);
        p.locations = [...new Map(p.work_modes.flatMap(m => next[m]).filter(x => key(x) !== key(worldwide)).map(x => [key(x), x])).values()];
      } });
    }
    const rawMin = job.experience_min_years ?? job.experience?.min;
    const rawMax = job.experience_max_years ?? job.experience?.max;
    const min = rawMin == null || rawMin === '' ? null : Number(rawMin);
    const max = rawMax == null || rawMax === '' ? null : Number(rawMax);
    if (Number.isFinite(min) && min >= 0 && min <= 30 && prefs.max_experience_years != null && Number.isFinite(Number(prefs.max_experience_years)) && min > Number(prefs.max_experience_years)) {
      changes.push({ label: `Increase maximum job experience to ${min} years`, apply(p) { p.max_experience_years = min; } });
    }
    if (Number.isFinite(max) && max >= 0 && max <= 30 && prefs.min_experience_years != null && max < Number(prefs.min_experience_years)) {
      changes.push({ label: `Lower minimum job experience to ${max} years`, apply(p) { p.min_experience_years = max; } });
    }
    const title = key(job.title);
    for (const [field, label, haystack] of [['title_exclude', 'title exclusion', title], ['excluded_role_terms', 'role exclusion', `${title} ${key(category)}`]]) {
      for (const term of list(prefs[field])) {
        if (haystack && haystack.includes(key(term))) changes.push({ label: `Remove ${label}: ${term}`, apply(p) { p[field] = list(p[field]).filter(x => key(x) !== key(term)); } });
      }
    }
    return changes;
  }

  function notice(message, callback) {
    if (typeof callback === 'function') { try { callback(message); return; } catch (_) {} }
    const box = document.createElement('div');
    box.setAttribute('role', 'alert');
    box.style.cssText = 'position:fixed;z-index:2147483647;right:1rem;bottom:1rem;max-width:30rem;padding:1rem;background:#fff;color:#222;border:2px solid #a22;border-radius:.5rem;box-shadow:0 4px 18px #0003';
    box.textContent = message;
    const close = document.createElement('button'); close.type = 'button'; close.textContent = 'Dismiss'; close.style.marginLeft = '1rem'; close.onclick = () => box.remove(); box.append(close); document.body.append(box);
  }

  function choose(changes) {
    return new Promise(resolve => {
      const previous = document.activeElement;
      const dialog = document.createElement('dialog');
      dialog.setAttribute('aria-labelledby', 'apply-preferences-heading');
      dialog.setAttribute('aria-describedby', 'apply-preferences-description');
      dialog.style.cssText = 'max-width:min(34rem,90vw);max-height:85vh;overflow:auto;border:1px solid #888;border-radius:.75rem;padding:1.5rem;color:#222;background:#fff;box-shadow:0 12px 50px #0006';
      const heading = document.createElement('h2'); heading.id = 'apply-preferences-heading'; heading.textContent = 'Update preferences for this job?';
      const description = document.createElement('p'); description.id = 'apply-preferences-description'; description.textContent = 'Select changes to include similar jobs in your preferences. Either choice opens the original job posting.';
      const group = document.createElement('fieldset'); const legend = document.createElement('legend'); legend.textContent = 'Suggested changes'; group.append(legend);
      const inputs = changes.map(change => { const label = document.createElement('label'); label.style.cssText = 'display:flex;gap:.6rem;margin:.7rem 0'; const input = document.createElement('input'); input.type = 'checkbox'; input.checked = true; label.append(input, document.createTextNode(change.label)); group.append(label); return input; });
      const actions = document.createElement('div'); actions.style.cssText = 'display:flex;flex-wrap:wrap;gap:.75rem;margin-top:1rem';
      const update = document.createElement('button'); update.type = 'button'; update.textContent = 'Save selected and apply';
      const skip = document.createElement('button'); skip.type = 'button'; skip.textContent = 'Apply without changes';
      actions.append(update, skip); dialog.append(heading, description, group, actions); document.body.append(dialog);
      let finished = false;
      function finish(selected) { if (finished) return; finished = true; dialog.close(); dialog.remove(); if (previous && previous.isConnected && typeof previous.focus === 'function') previous.focus(); resolve(selected); }
      update.onclick = () => finish(changes.filter((_, i) => inputs[i].checked));
      skip.onclick = () => finish([]);
      dialog.addEventListener('cancel', event => { event.preventDefault(); finish([]); });
      try { dialog.showModal(); skip.focus(); } catch (_) { dialog.remove(); resolve([]); }
    });
  }

  // fetchPreferences resolves to preferences or {preferences}; savePreferences receives
  // the complete writable preferences object and must reject/throw on failed saves.
  function open(options) {
    const job = options.job || {};
    const url = String(options.url || job.url || '');
    let parsed;
    try { parsed = new URL(url, window.location.href); } catch (_) { throw new Error('A valid job URL is required.'); }
    if (!/^https?:$/.test(parsed.protocol) || !url || url === '#') throw new Error('A valid job URL is required.');
    let reserved = null;
    try { reserved = window.open('', '_blank'); if (reserved) reserved.opener = null; } catch (_) {}
    let opened = false;
    function navigate() {
      if (opened) return;
      opened = true;
      try { if (reserved && !reserved.closed) { reserved.location.href = parsed.href; return; } } catch (_) {}
      window.location.assign(parsed.href);
    }
    return (async () => {
      let prefs;
      try {
        const response = await options.fetchPreferences();
        prefs = response && (response.preferences || response);
        if (!prefs || typeof prefs !== 'object' || Array.isArray(prefs)) throw new Error('Invalid preferences');
      } catch (_) {
        navigate(); notice('Could not load preferences. The job posting is opening without changes.', options.onError);
        return { choice: 'unchanged', saved: false, error: 'fetch' };
      }
      const changes = proposals(job, prefs);
      if (!changes.length) { navigate(); return { choice: 'unchanged', saved: false }; }
      const selected = await choose(changes);
      if (!selected.length) { navigate(); return { choice: 'unchanged', saved: false }; }
      const payload = Object.fromEntries(fields.filter(field => Object.prototype.hasOwnProperty.call(prefs, field)).map(field => [field, prefs[field]]));
      selected.forEach(change => change.apply(payload));
      let save;
      try { save = Promise.resolve(options.savePreferences(payload)); } catch (error) { save = Promise.reject(error); }
      // Open the posting immediately, even if the browser blocked the reserved window.
      navigate();
      try { await save; navigate(); return { choice: 'save', saved: true, preferences: payload }; }
      catch (_) { navigate(); notice('Could not save preferences. The job posting is opening; your preferences were not changed.', options.onError); return { choice: 'save', saved: false, error: 'save' }; }
    })().catch(error => { navigate(); notice('Could not update preferences. The job posting is opening.', options.onError); return { choice: 'unchanged', saved: false, error: error.message }; });
  }
  window.ApplyPreferences = Object.freeze({ open });
})();

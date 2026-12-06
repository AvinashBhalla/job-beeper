/* First-run profile and preference wizard. Loaded explicitly by the app shell. */
(function exposeOnboarding(global) {
  'use strict';

  const WORK_MODES = ['On-site', 'Hybrid', 'Remote'];
  const WORLDWIDE_LOCATION = 'Anywhere in the World';

  const ROLE_CATEGORIES = [
    'Backend', 'Frontend', 'Full Stack', 'Mobile', 'Engineering', 'Data & AI', 'DevOps & SRE',
    'QA & Testing', 'Security', 'Product', 'Design', 'Sales', 'Marketing', 'Customer Success',
    'Business & Finance', 'Operations', 'HR & Recruiting', 'Support', 'Research',
  ];
  const LIST_FIELDS = [
    { key: 'target_roles', kind: 'role', label: 'Job categories', placeholder: 'Type to search job categories', hint: 'Suggest a category' },
    { key: 'skills', kind: 'skill', label: 'Skills', placeholder: 'Type to search skills', hint: 'Suggest a skill' },
  ];
  const MODE_LOCATION_FIELDS = WORK_MODES.map((mode) => ({
    mode,
    key: `locations_${mode.toLowerCase().replace(/[^a-z]+/g, '_').replace(/^_|_$/g, '')}`,
    kind: 'location',
    label: `${mode} locations`,
    placeholder: 'Search a country, state, or city',
    hint: 'Suggest a location',
  }));

  function modeLocationField(key) {
    return MODE_LOCATION_FIELDS.find((field) => field.key === key) || null;
  }

  function pickerFieldInfo(key) {
    return LIST_FIELDS.find((field) => field.key === key) || modeLocationField(key);
  }

  function isLocationPicker(key) {
    return Boolean(modeLocationField(key));
  }

  function escapeHtml(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, (char) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    })[char]);
  }

  function strings(value) {
    if (!Array.isArray(value)) return [];
    return [...new Set(value.map((item) => String(item || '').trim()).filter(Boolean))];
  }

  function locationValues(value) {
    const values = strings(value);
    return values.some((item) => item.toLocaleLowerCase() === WORLDWIDE_LOCATION.toLocaleLowerCase())
      ? [WORLDWIDE_LOCATION]
      : values;
  }

  function mergeUnique(existing, incoming) {
    const values = [...strings(existing), ...strings(incoming)];
    const seen = new Set();
    return values.filter((value) => {
      const key = value.normalize('NFKC').toLocaleLowerCase();
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
  }

  function properCaseName(value) {
    const name = String(value || '').trim().replace(/\s+/g, ' ');
    if (!name) return '';
    return name.split(/(\s+)/).map((word) => {
      if (!word.trim()) return word;
      return word.split(/(['’-])/).map((part) => {
        if (/^['’-]$/.test(part) || !part) return part;
        const first = [...part][0] || '';
        const isUniformCase = part === part.toLocaleUpperCase() || part === part.toLocaleLowerCase();
        if (!isUniformCase && first === first.toLocaleUpperCase()) return part;
        return part.toLocaleLowerCase().replace(/^(\p{L})/u, (letter) => letter.toLocaleUpperCase());
      }).join('');
    }).join('');
  }

  function countryFlag(region) {
    const code = String(region || '').trim().toUpperCase();
    if (!/^[A-Z]{2}$/.test(code)) return '🌐';
    return [...code].map((letter) => String.fromCodePoint(127397 + letter.charCodeAt(0))).join('');
  }

  function countryCallingDigits(country) {
    return String(country?.calling_code || '').replace(/\D/g, '');
  }

  function parsedPhoneParts(rawValue, countries, fallbackRegion) {
    const raw = String(rawValue || '').trim();
    if (!raw) return null;
    const startsInternational = raw.startsWith('+') || raw.startsWith('00');
    const digits = raw.replace(/\D/g, '');
    if (!digits) return null;
    if (startsInternational) {
      const internationalDigits = raw.startsWith('00') ? digits.slice(2) : digits;
      const matches = countries.filter((country) => {
        const calling = countryCallingDigits(country);
        return calling && internationalDigits.startsWith(calling);
      }).sort((a, b) => countryCallingDigits(b).length - countryCallingDigits(a).length);
      const selected = matches.find((country) => country.region === fallbackRegion) || matches[0];
      if (selected) return { region: selected.region, number: internationalDigits.slice(countryCallingDigits(selected).length) };
    }
    return { region: fallbackRegion, number: digits };
  }

  function classifyRoleCategory(value) {
    const title = String(value || '').toLowerCase().replace(/[^a-z0-9+#./ -]+/g, ' ');
    const rules = [
      ['Full Stack', /\b(full.?stack|fullstack)\b/],
      ['Backend', /\b(back.?end|server.?side)\b/],
      ['Frontend', /\b(front.?end|ui engineer|web ui)\b/],
      ['Mobile', /\b(mobile|android|ios)\b/],
      ['DevOps & SRE', /\b(devops|sre|site reliability|platform|cloud|infrastructure|build engineer)\b/],
      ['QA & Testing', /\b(qa|quality assurance|test engineer|testing|automation test)\b/],
      ['Data & AI', /\b(data|machine learning|ml|ai|analytics|bi engineer|data scientist)\b/],
      ['Security', /\b(security|cybersecurity|infosec)\b/],
      ['Product', /\b(product manager|product owner|product management)\b/],
      ['Design', /\b(design|ux|ui\/ux|user experience)\b/],
      ['Sales', /\b(sales|account executive|business development|presales|pre sales)\b/],
      ['Marketing', /\b(marketing|communications|growth marketing)\b/],
      ['Customer Success', /\b(customer success|customer experience|client success)\b/],
      ['Business & Finance', /\b(finance|accounting|business analyst|financial|risk analyst)\b/],
      ['HR & Recruiting', /\b(recruit|talent acquisition|human resources|hr)\b/],
      ['Operations', /\b(operations|program manager|project manager|supply chain)\b/],
      ['Support', /\b(support|help desk|service desk|technical assistance)\b/],
      ['Research', /\b(research|scientist)\b/],
      ['Engineering', /\b(engineer|developer|programmer|software|backend|back-end|frontend|front-end|full.?stack|mobile|web)\b/],
    ];
    for (const [category, pattern] of rules) if (pattern.test(title)) return category;
    return ROLE_CATEGORIES.find((category) => category.toLowerCase() === title.trim()) || null;
  }

  function roleCategories(values) {
    return mergeUnique([], strings(values).map(classifyRoleCategory).filter(Boolean));
  }

  function roleLabels(values) {
    return [...new Set(strings(values).map((value) => (
      ROLE_CATEGORIES.find((category) => category.toLowerCase() === value.toLowerCase()) || value
    )))];
  }

  function optionPath(item) {
    if (Array.isArray(item?.path)) return item.path.map((part) => typeof part === 'string' ? part : part?.label).filter(Boolean).join(', ');
    return String(item?.path || '').trim();
  }

  function normalizedTaxonomyValue(value) {
    return String(value || '').normalize('NFKC').toLocaleLowerCase().replace(/[^\p{L}\p{N}+#]+/gu, ' ').trim().replace(/\s+/g, ' ');
  }

  const ROLE_CATEGORY_COVERAGE = {
    'Business & Finance': ['Finance & Accounting', 'Business Analysis'],
    Engineering: ['Engineering (Unspecified)'],
    'Data & AI': ['Data Engineering', 'Data Science & Analytics', 'AI & Machine Learning'],
    'QA & Testing': ['QA & Test Engineering'],
    Security: ['Cybersecurity'],
    Product: ['Product Management'],
    Design: ['UX/UI Design', 'Graphic & Visual Design'],
    Sales: ['Sales & Business Development'],
    Marketing: ['Marketing & Communications'],
    Operations: ['Operations & Supply Chain'],
    'HR & Recruiting': ['Human Resources & Recruiting'],
    Support: ['Customer Support', 'IT Support & Systems Administration'],
    Research: ['Research & Laboratory Science'],
  };

  function selectedRoleCoversSuggestion(selectedRoles, suggestion) {
    const suggestionKey = normalizedTaxonomyValue(suggestion);
    return selectedRoles.some((selected) => (
      normalizedTaxonomyValue(selected) === suggestionKey
      || (ROLE_CATEGORY_COVERAGE[selected] || []).some((child) => normalizedTaxonomyValue(child) === suggestionKey)
    ));
  }

  function hasExactTaxonomyOption(items, query, kind) {
    const normalizedQuery = normalizedTaxonomyValue(query);
    if (!normalizedQuery) return false;
    return items.some((item) => {
      const path = kind === 'location' ? optionPath(item) : '';
      const candidates = [item?.label, path, ...(path ? path.split(',') : [])];
      return candidates.some((candidate) => normalizedTaxonomyValue(candidate) === normalizedQuery);
    });
  }

  function taxonomyValue(item, kind) {
    const label = String(item?.label || '').trim();
    if (!label) return '';
    if (kind === 'role') return ROLE_CATEGORIES.find((category) => category.toLowerCase() === label.toLowerCase()) || label;
    if (kind === 'location') return optionPath(item) || label;
    return label;
  }

  function normalizePosition(position = {}) {
    const fields = position.fields && typeof position.fields === 'object' ? position.fields : position;
    return {
      title: String(fields.title || fields.position || '').trim(),
      company: String(fields.company || fields.company_name || fields['company name'] || '').trim(),
      location: String(fields.location || '').trim(),
      start_date: String(fields.start_date || fields.started_on || fields['started on'] || '').trim(),
      end_date: String(fields.end_date || fields.finished_on || fields['finished on'] || '').trim(),
    };
  }

  function positionKey(position) {
    return [position.title, position.company, position.location, position.start_date, position.end_date]
      .map((value) => value.toLowerCase()).join('|');
  }

  function openLinkedInGuide(trigger) {
    const dialog = document.createElement('dialog');
    dialog.className = 'jb-onboarding__help-dialog';
    dialog.setAttribute('aria-labelledby', 'jb-linkedin-help-title');
    dialog.innerHTML = `
      <h2 id="jb-linkedin-help-title">Get your LinkedIn export</h2>
      <ol>
        <li>On a computer, open <a href="https://www.linkedin.com/mypreferences/d/download-my-data" target="_blank" rel="noopener noreferrer">https://www.linkedin.com/mypreferences/d/download-my-data</a> and sign in.</li>
        <li>Choose the larger/full archive option instead of selecting individual data categories, then request the archive.</li>
        <li>When LinkedIn emails you the download link, save the ZIP and upload it here as it is. Do not unzip it or choose an individual file from inside.</li>
      </ol>
      <p>We receive the ZIP and read supported profile files to suggest roles and skills. We discard the archive after parsing.</p>
      <form method="dialog"><button class="jb-onboarding__button jb-onboarding__button--primary" autofocus>Done</button></form>`;
    document.body.append(dialog);
    dialog.addEventListener('close', () => { dialog.remove(); trigger?.focus(); }, { once: true });
    dialog.showModal();
  }

  function mount({ root, client, user = {}, onComplete, onCancel } = {}) {
    if (!root || !client || typeof client.request !== 'function') {
      throw new TypeError('JobBeeperOnboarding.mount requires root and a client with request().');
    }

    const initialLegacyLocations = strings(user.profile?.locations);
    const savedModeLocations = user.profile?.work_mode_locations && typeof user.profile.work_mode_locations === 'object'
      ? user.profile.work_mode_locations : null;
    const workModeLocations = Object.fromEntries(WORK_MODES.map((mode) => {
      const saved = savedModeLocations?.[mode];
      const values = locationValues(Array.isArray(saved) ? saved : initialLegacyLocations);
      return [mode, mode === 'Remote' && user.profile?.remote_worldwide
        ? [WORLDWIDE_LOCATION]
        : values];
    }));
    const state = {
      step: 0,
      busy: false,
      resumeFile: null,
      resumeReviewed: false,
      nameEdited: false,
      phoneEdited: false,
      phoneCountries: [],
      phoneValidation: null,
      pendingParsedPhone: '',
      parseQueue: Promise.resolve(),
      pendingParses: 0,
      pendingResumeParses: 0,
      uploadVersions: { resume: 0, linkedin: 0 },
      careerEvidence: { resume: [], linkedin: [] },
      destroyed: false,
      linkedinFile: null,
      linkedinImported: false,
      data: {
        name: user.name || user.full_name || user.profile?.name || '',
        phone: user.phone || user.profile?.phone || '',
        target_roles: roleLabels(user.profile?.target_roles),
        skills: strings(user.profile?.skills),
        work_mode_locations: workModeLocations,
        hybrid_includes_onsite_locations: Boolean(user.profile?.hybrid_includes_onsite_locations),
        hybrid_excluded_onsite_locations: strings(user.profile?.hybrid_excluded_onsite_locations),
        work_modes: Array.isArray(user.profile?.work_modes) ? user.profile.work_modes.filter((mode) => WORK_MODES.includes(mode)) : [],
        remote_worldwide: workModeLocations.Remote.length === 1 && workModeLocations.Remote[0] === WORLDWIDE_LOCATION,
        candidate_experience_years: '',
        certifications: strings(user.profile?.certifications),
        education: [],
        positions: Array.isArray(user.profile?.positions) ? user.profile.positions.map(normalizePosition) : [],
        projects: [],
      },
    };
    const suggestionFields = ['target_roles', 'skills', 'certifications'];
    const suggestionSources = Object.fromEntries(['resume', 'linkedin'].map((source) => [
      source, Object.fromEntries(suggestionFields.map((field) => [field, []])),
    ]));
    const manualSuggestions = Object.fromEntries(suggestionFields.map((field) => [field, new Set(
      strings(state.data[field]).map(normalizedTaxonomyValue),
    )]));
    let roleSuggestionTimer = 0;
    let roleSuggestionRequest = 0;

    root.innerHTML = `
      <section class="jb-onboarding" aria-labelledby="jb-onboarding-title">
        <header class="jb-onboarding__header">
          <div class="jb-onboarding__header-top">
            <p class="jb-onboarding__eyebrow">WELCOME TO <em class="brand-word">BREAK-UP</em></p>
            <div class="jb-onboarding__header-actions">
              <button class="jb-onboarding__back-arrow" data-action="back" type="button" aria-label="Go back to the previous step" title="Back" hidden><svg aria-hidden="true" viewBox="0 0 24 24"><path d="m15 18-6-6 6-6M9 12h12" /></svg></button>
              <button class="jb-onboarding__cancel" data-action="cancel" type="button">Cancel setup</button>
              <button class="jb-onboarding__button jb-onboarding__button--primary" data-action="next" type="button">Continue</button>
            </div>
          </div>
          <h1 id="jb-onboarding-title">Build your job profile</h1>
          <p>We’ll use your experience and preferences to find relevant opportunities. You can update these any time.</p>
        </header>
        <ol class="jb-onboarding__steps" aria-label="Setup progress">
          <li data-step-label="0" aria-current="step"><span>1</span><b>Your details</b></li>
          <li data-step-label="1"><span>2</span><b>Experience</b></li>
          <li data-step-label="2"><span>3</span><b>Review</b></li>
        </ol>
        <div class="jb-onboarding__notice" data-role="notice" role="status" aria-live="polite" hidden></div>
        <div class="jb-onboarding__parse-progress" data-role="resume-parse-progress" role="status" aria-live="polite" hidden>
          <div class="jb-onboarding__parse-animation" data-role="resume-parse-animation" aria-hidden="true"></div>
          <div class="jb-onboarding__parse-status">
            <p><strong data-role="resume-parse-title">Reading your resume</strong><span data-role="resume-parse-copy">Preparing your suggested experience, skills and contact details…</span></p>
          </div>
        </div>
        <form class="jb-onboarding__form" novalidate>
          <section class="jb-onboarding__panel" data-panel="0" aria-labelledby="jb-details-heading">
              <h2 id="jb-details-heading" tabindex="-1">Your details</h2>
            <div class="jb-onboarding__grid">
              <label class="jb-onboarding__field"><span class="jb-onboarding__field-title">Name <span class="jb-onboarding__required" aria-hidden="true">*</span></span>
                <input name="name" type="text" autocomplete="name" maxlength="120" required aria-describedby="jb-name-error">
                <small class="jb-onboarding__field-error" data-field-error="name" id="jb-name-error" role="alert" hidden></small>
              </label>
              <div class="jb-onboarding__field"><span class="jb-onboarding__field-title" id="jb-phone-title">Phone</span>
                <span class="jb-onboarding__phone-control">
                  <select name="phone_region" autocomplete="tel-country-code" aria-labelledby="jb-phone-title" aria-describedby="jb-phone-error"><option value="">Loading countries…</option></select>
                  <input name="phone" type="tel" autocomplete="tel-national" inputmode="numeric" pattern="[0-9]*" maxlength="15" aria-label="National phone number" aria-describedby="jb-phone-error">
                </span>
                <small class="jb-onboarding__field-error" data-field-error="phone" id="jb-phone-error" role="alert" hidden></small>
              </div>
            </div>
            <div class="jb-onboarding__uploads">
            <div class="jb-onboarding__upload">
              <div><h3>Resume <span class="jb-onboarding__required" aria-hidden="true">*</span></h3><p>Choose a PDF or DOCX and we’ll extract a draft profile automatically.</p></div>
              <label class="jb-onboarding__file">Choose resume
                <input data-file="resume" type="file" accept=".pdf,.docx,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document" aria-describedby="jb-resume-file-name jb-resume-help jb-resume-error">
              </label>
              <p id="jb-resume-file-name" class="jb-onboarding__file-name">No resume selected</p>
              <p id="jb-resume-help" class="jb-onboarding__fineprint">PDF or DOCX, up to 5 MB. Files are discarded after parsing. If you opt in after review, selected structured career details are saved to your private Resume profile and can be deleted any time.</p>
              <small class="jb-onboarding__field-error" data-field-error="resume" id="jb-resume-error" role="alert" hidden></small>
            </div>
            <div class="jb-onboarding__upload jb-onboarding__upload--optional">
              <div><h3>LinkedIn profile export</h3><p>Add your LinkedIn export now, or add it later in Preferences.</p><button class="jb-onboarding__help-link" data-action="linkedin-help" type="button">How to get your LinkedIn export</button></div>
              <label class="jb-onboarding__file">Choose LinkedIn export
                <input data-file="linkedin" type="file" accept=".zip,application/zip" aria-describedby="jb-linkedin-file-name jb-linkedin-help jb-linkedin-error">
              </label>
              <p id="jb-linkedin-file-name" class="jb-onboarding__file-name">No export selected</p>
              <p id="jb-linkedin-help" class="jb-onboarding__fineprint">ZIP, up to 20 MB. Optional. The archive is discarded after parsing; selected details are saved only if you opt in after review.</p>
              <small class="jb-onboarding__field-error" data-field-error="linkedin" id="jb-linkedin-error" role="alert" hidden></small>
            </div>
            </div>
          </section>
          <section class="jb-onboarding__panel" data-panel="1" aria-labelledby="jb-experience-heading" hidden>
            <h2 id="jb-experience-heading" tabindex="-1">Experience and job preferences</h2>
            <p class="jb-onboarding__subheading">Review the categories and skills suggested from your files. You can change them at any time.</p>
            <div class="jb-onboarding__grid jb-onboarding__lists"></div>
            <label class="jb-onboarding__field jb-onboarding__experience"><span class="jb-onboarding__field-title">Your experience (years) <span class="jb-onboarding__required" aria-hidden="true">*</span></span>
              <input name="candidate_experience_years" type="number" min="0" max="70" step="0.1" inputmode="decimal" required aria-describedby="jb-candidate-experience-error">
              <small class="jb-onboarding__field-error" data-field-error="candidate_experience_years" id="jb-candidate-experience-error" role="alert" hidden></small>
            </label>
          </section>
          <section class="jb-onboarding__panel" data-panel="2" aria-labelledby="jb-review-heading" hidden>
            <h2 id="jb-review-heading" tabindex="-1">Review your profile</h2>
            <p class="jb-onboarding__subheading">These details will be used to score jobs and set up your preferences.</p>
            <div class="jb-onboarding__review" data-role="review"></div>
            <div data-role="career-evidence-section" hidden>
              <h3>Career evidence for future resume tailoring</h3>
              <p class="jb-onboarding__subheading">Select the source-backed details to keep. Resume files are discarded; only selected text snippets and their source labels are saved. No hosted AI service receives your resume.</p>
              <div class="career-evidence-list" data-role="career-evidence-review"></div>
              <label class="jb-onboarding__confirm"><input type="checkbox" name="career_evidence_consent"><span>Save the selected career evidence to my private profile. I can delete it later from Resume.</span></label>
            </div>
            <label class="jb-onboarding__confirm"><input type="checkbox" name="resume_reviewed" required><span>I reviewed the extracted details and corrected anything that was inaccurate.</span></label>
            <small class="jb-onboarding__field-error" data-field-error="resume_reviewed" role="alert" hidden></small>
          </section>
          <footer class="jb-onboarding__footer">
            <div class="jb-onboarding__footer-nav" data-footer-nav hidden>
              <button class="jb-onboarding__button" data-action="back" type="button">Previous</button>
              <button class="jb-onboarding__cancel" data-action="cancel" type="button">Cancel setup</button>
              <button class="jb-onboarding__button jb-onboarding__button--primary" data-action="next" type="button">Continue</button>
            </div>
            <button class="jb-onboarding__button jb-onboarding__button--primary" data-action="submit" type="submit" hidden>Save profile and continue</button>
          </footer>
        </form>
      </section>`;

    const form = root.querySelector('form');
    const notice = root.querySelector('[data-role="notice"]');
    const pickers = Object.fromEntries([...LIST_FIELDS, ...MODE_LOCATION_FIELDS].map(({ key }) => [key, {
      query: '', items: [], parent: null, trail: [], opened: false, loading: false, error: '',
      timer: null, controller: null, requestId: 0,
    }]));

    function selectedValues(key) {
      const locationField = modeLocationField(key);
      return locationField ? state.data.work_mode_locations[locationField.mode] : state.data[key];
    }

    function setSelectedValues(key, values) {
      const locationField = modeLocationField(key);
      if (!locationField) {
        const previous = strings(state.data[key]);
        const next = strings(values);
        if (manualSuggestions[key]) {
          const previousKeys = new Set(previous.map(normalizedTaxonomyValue));
          const nextKeys = new Set(next.map(normalizedTaxonomyValue));
          next.forEach((value) => {
            const normalized = normalizedTaxonomyValue(value);
            if (!previousKeys.has(normalized)) manualSuggestions[key].add(normalized);
          });
          previous.forEach((value) => {
            const normalized = normalizedTaxonomyValue(value);
            if (!nextKeys.has(normalized)) manualSuggestions[key].delete(normalized);
          });
        }
        state.data[key] = next;
        return;
      }
      state.data.work_mode_locations[locationField.mode] = locationValues(values);
      if (locationField.mode === 'On-site') syncHybridLocationsFromOnsite();
      if (locationField.mode === 'Hybrid') updateHybridLocationInheritanceFromHybrid();
      state.data.remote_worldwide = state.data.work_mode_locations.Remote.length === 1
        && state.data.work_mode_locations.Remote[0] === WORLDWIDE_LOCATION;
    }

    function locationKey(value) {
      return String(value || '').normalize('NFKC').trim().toLocaleLowerCase();
    }

    function locationsOverlap(first, second) {
      const firstValues = strings(first);
      const secondValues = strings(second);
      if (secondValues.some((value) => locationKey(value) === locationKey(WORLDWIDE_LOCATION))) return firstValues.length > 0;
      const values = new Set(secondValues.map(locationKey));
      return firstValues.some((value) => values.has(locationKey(value)));
    }

    function syncHybridLocationsFromOnsite() {
      if (!state.data.hybrid_includes_onsite_locations) return;
      const onsiteSelected = state.data.work_modes.includes('On-site');
      const hybridSelected = state.data.work_modes.includes('Hybrid');
      if (!onsiteSelected || !hybridSelected) {
        state.data.hybrid_includes_onsite_locations = false;
        state.data.hybrid_excluded_onsite_locations = [];
        return;
      }
      const onsite = state.data.work_mode_locations['On-site'] || [];
      const onsiteKeys = new Set(onsite.map(locationKey));
      const excluded = new Set(state.data.hybrid_excluded_onsite_locations.map(locationKey));
      state.data.hybrid_excluded_onsite_locations = state.data.hybrid_excluded_onsite_locations
        .filter((value) => onsiteKeys.has(locationKey(value)));
      const inherited = onsite.filter((value) => !excluded.has(locationKey(value)));
      const hybrid = locationValues(mergeUnique(state.data.work_mode_locations.Hybrid || [], inherited));
      state.data.work_mode_locations.Hybrid = hybrid;
      if (!locationsOverlap(onsite, hybrid)) {
        state.data.hybrid_includes_onsite_locations = false;
        state.data.hybrid_excluded_onsite_locations = [];
      }
      const hybridField = MODE_LOCATION_FIELDS.find((field) => field.mode === 'Hybrid');
      if (hybridField) {
        if (hybrid.length) clearFieldErrors(hybridField.key);
        updatePicker(hybridField.key);
      }
    }

    function removeOnsiteLocationsFromHybrid(onsiteValues) {
      const onsiteKeys = new Set(strings(onsiteValues).map(locationKey));
      if (!onsiteKeys.size) return;
      const hybrid = (state.data.work_mode_locations.Hybrid || [])
        .filter((value) => !onsiteKeys.has(locationKey(value)));
      state.data.work_mode_locations.Hybrid = hybrid;
      const hybridField = MODE_LOCATION_FIELDS.find((field) => field.mode === 'Hybrid');
      if (hybridField) updatePicker(hybridField.key);
    }

    function updateHybridLocationInheritanceFromHybrid() {
      if (!state.data.hybrid_includes_onsite_locations) return;
      const onsite = state.data.work_mode_locations['On-site'] || [];
      const hybrid = state.data.work_mode_locations.Hybrid || [];
      const hybridKeys = new Set(hybrid.map(locationKey));
      state.data.hybrid_excluded_onsite_locations = onsite.filter((value) => !hybridKeys.has(locationKey(value)));
      if (!locationsOverlap(onsite, hybrid)) {
        state.data.hybrid_includes_onsite_locations = false;
        state.data.hybrid_excluded_onsite_locations = [];
      }
      syncModeLocationControls();
    }

    function enableHybridOnsiteLocations(enabled) {
      if (!enabled) removeOnsiteLocationsFromHybrid(state.data.work_mode_locations['On-site'] || []);
      state.data.hybrid_includes_onsite_locations = enabled;
      state.data.hybrid_excluded_onsite_locations = [];
      if (enabled) syncHybridLocationsFromOnsite();
      syncModeLocationControls();
    }

    function legacyLocations() {
      return [...new Set(WORK_MODES.flatMap((mode) => state.data.work_mode_locations[mode]
        .filter((value) => value !== WORLDWIDE_LOCATION)))];
    }

    function showMessage(message, kind = 'error') {
      notice.textContent = message;
      notice.dataset.kind = kind;
      notice.hidden = !message;
    }

    let lottiePlayerPromise;
    let resumeParseAnimation;
    let resumeParseHideTimer;
    const resumeParseFadeMs = 420;
    function setResumeParseProgress(visible, queued = false) {
      const progress = root.querySelector('[data-role="resume-parse-progress"]');
      const animationContainer = root.querySelector('[data-role="resume-parse-animation"]');
      const onboarding = root.querySelector('.jb-onboarding');
      if (!progress || !animationContainer) return;
      if (resumeParseHideTimer) {
        window.clearTimeout(resumeParseHideTimer);
        resumeParseHideTimer = null;
      }
      const title = progress.querySelector('[data-role="resume-parse-title"]');
      const copy = progress.querySelector('[data-role="resume-parse-copy"]');
      if (title) title.textContent = queued ? 'Resume queued' : 'Reading your resume';
      if (copy) copy.textContent = queued
        ? 'It will start as soon as the current upload finishes.'
        : 'Preparing your suggested experience, skills and contact details…';
      if (!visible) {
        progress.classList.remove('is-visible');
        resumeParseHideTimer = window.setTimeout(() => {
          if (state.pendingResumeParses > 0) return;
          progress.hidden = true;
          form.inert = false;
          onboarding?.classList.remove('is-parsing-resume', 'has-resume-parse-animation');
          resumeParseAnimation?.destroy();
          resumeParseAnimation = null;
          animationContainer.replaceChildren();
          resumeParseHideTimer = null;
        }, resumeParseFadeMs);
        return;
      }
      const progressWasHidden = progress.hidden;
      progress.hidden = false;
      form.inert = true;
      onboarding?.classList.add('is-parsing-resume');
      if (progressWasHidden) {
        window.requestAnimationFrame(() => {
          if (state.pendingResumeParses > 0 && !state.destroyed) progress.classList.add('is-visible');
        });
      } else {
        progress.classList.add('is-visible');
      }
      onboarding?.classList.remove('has-resume-parse-animation');
      if (resumeParseAnimation) return;
      const prefersReducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches || false;
      if (!lottiePlayerPromise) {
        lottiePlayerPromise = new Promise((resolve) => {
          const script = document.createElement('script');
          script.src = '/dashboard/vendor/lottie.min.js';
          script.async = true;
          script.onload = () => resolve(window.lottie?.loadAnimation ? window.lottie : null);
          script.onerror = () => resolve(null);
          document.head.append(script);
        });
      }
      void lottiePlayerPromise.then((player) => {
        if (state.destroyed || !root.isConnected || !state.pendingResumeParses || resumeParseAnimation) return;
        if (!player) return;
        const animation = player.loadAnimation({
          container: animationContainer,
          renderer: 'svg',
          loop: true,
          autoplay: !prefersReducedMotion,
          path: '/dashboard/animations/resume-parsing.json?v=csp-safe-20261206',
          rendererSettings: { preserveAspectRatio: 'xMidYMid meet' },
        });
        animation.setSubframe(false);
        resumeParseAnimation = animation;
        animation.addEventListener('DOMLoaded', () => {
          if (resumeParseAnimation !== animation || state.destroyed) return;
          onboarding?.classList.add('has-resume-parse-animation');
          if (prefersReducedMotion) animation.goToAndStop(0, true);
        });
        const useSpinnerFallback = () => {
          if (resumeParseAnimation !== animation) return;
          onboarding?.classList.remove('has-resume-parse-animation');
          animation.destroy();
          animationContainer.replaceChildren();
          resumeParseAnimation = null;
        };
        animation.addEventListener('data_failed', useSpinnerFallback);
        animation.addEventListener('error', useSpinnerFallback);
      }).catch(() => {});
    }

    function setFieldError(key, message) {
      const error = root.querySelector(`[data-field-error="${key}"]`);
      if (!error) return;
      error.textContent = message || '';
      error.hidden = !message;
      const controls = key === 'phone'
        ? [form.elements.phone, form.elements.phone_region]
        : key === 'work_modes'
          ? [...form.querySelectorAll('input[name="work_modes"]')]
          : modeLocationField(key)
            ? [root.querySelector(`[data-picker-search="${key}"]`)]
          : key === 'resume_reviewed'
            ? [form.elements.resume_reviewed]
            : key === 'resume'
              ? [form.querySelector('[data-file="resume"]')]
              : key === 'linkedin'
                ? [form.querySelector('[data-file="linkedin"]')]
              : key === 'target_roles'
                ? [root.querySelector('[data-picker-search="target_roles"]')]
                : [form.elements[key]];
      controls.filter(Boolean).forEach((control) => {
        if (message) control.setAttribute('aria-invalid', 'true');
        else control.removeAttribute('aria-invalid');
      });
    }

    function clearFieldErrors(...keys) {
      keys.forEach((key) => setFieldError(key, ''));
    }

    function validatePreferencesStep() {
      updateDataFromForm();
      const experience = state.data.candidate_experience_years;
      const missingLocationModes = state.data.work_modes.filter((mode) => !state.data.work_mode_locations[mode]?.length);
      const invalid = {
        target_roles: !state.data.target_roles.length,
        candidate_experience_years: experience === '' || !Number.isFinite(experience) || experience < 0 || experience > 70,
        work_modes: !state.data.work_modes.length,
      };
      setFieldError('target_roles', invalid.target_roles ? 'Choose at least one job category before reviewing your profile.' : '');
      setFieldError('candidate_experience_years', invalid.candidate_experience_years
        ? (experience === '' ? 'Enter your total experience, or enter 0 if you have none.' : 'Enter your experience in years (0 to 70).')
        : '');
      setFieldError('work_modes', invalid.work_modes ? 'Choose at least one preferred work mode.' : '');
      MODE_LOCATION_FIELDS.forEach(({ mode, key }) => {
        setFieldError(key, missingLocationModes.includes(mode) ? `Choose at least one location for ${mode} jobs.` : '');
      });
      return ['target_roles', 'candidate_experience_years', 'work_modes', ...MODE_LOCATION_FIELDS.map(({ key }) => key)]
        .find((key) => invalid[key] || missingLocationModes.some((mode) => modeLocationField(key)?.mode === mode)) || '';
    }

    function focusPreferencesError(key) {
      const controls = {
        target_roles: root.querySelector('[data-picker-search="target_roles"]'),
        candidate_experience_years: form.elements.candidate_experience_years,
        work_modes: root.querySelector('input[name="work_modes"]'),
      };
      (controls[key] || root.querySelector(`[data-picker-search="${key}"]`))?.focus();
    }

    function setBusy(busy, label) {
      state.busy = busy;
      root.querySelectorAll('button').forEach((button) => {
        button.disabled = busy;
      });
      root.querySelectorAll('input[type="file"]').forEach((input) => { input.disabled = busy; });
      root.setAttribute('aria-busy', String(busy));
      if (label) showMessage(label, 'loading');
    }

    function updateDataFromForm() {
      state.data.name = form.elements.name.value.trim();
      state.data.phone = form.elements.phone.value.trim();
      const exp = form.elements.candidate_experience_years.value;
      state.data.candidate_experience_years = exp === '' ? '' : Number(exp);
      state.data.work_modes = [...form.querySelectorAll('input[name="work_modes"]:checked')].map((input) => input.value);
      state.data.remote_worldwide = state.data.work_mode_locations.Remote.length === 1
        && state.data.work_mode_locations.Remote[0] === WORLDWIDE_LOCATION;
    }

    function apiErrorMessage(body, response) {
      const detail = body?.detail ?? body?.message ?? body?.error;
      if (typeof detail === 'string' && detail.trim()) return detail;
      if (detail != null) {
        try { return JSON.stringify(detail); } catch (_) { /* use status fallback */ }
      }
      return `Request failed${response?.status ? ` (${response.status})` : ''}. Please try again.`;
    }

    async function requestJson(path, options) {
      const response = await client.request(path, options);
      let body = null;
      try {
        body = await response.json();
      } catch (_) {
        if (response.ok !== false) throw new Error('The server returned an invalid response. Please try again.');
      }
      if (response.ok === false) throw new Error(apiErrorMessage(body, response));
      return body;
    }

    function scheduleRoleSuggestions(delay = 180) {
      const panel = root.querySelector('[data-role="role-suggestions"]');
      const status = root.querySelector('[data-role="role-suggestions-status"]');
      const mount = root.querySelector('[data-role="role-suggestions-list"]');
      if (!panel || !status || !mount) return;
      const skills = strings(state.data.skills);
      const requestId = ++roleSuggestionRequest;
      clearTimeout(roleSuggestionTimer);
      if (!skills.length) {
        panel.hidden = true;
        mount.replaceChildren();
        status.textContent = '';
        return;
      }
      panel.hidden = false;
      status.textContent = 'Finding categories that use your selected skills…';
      mount.replaceChildren();
      roleSuggestionTimer = setTimeout(async () => {
        try {
          const result = await requestJson('/profile-taxonomy/suggested-roles', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ skills }),
          });
          if (requestId !== roleSuggestionRequest) return;
          const suggestions = Array.isArray(result?.suggestions) ? result.suggestions : [];
          if (!suggestions.length) {
            status.textContent = 'No category suggestions yet. Add more specific skills or choose categories from the list above.';
            return;
          }
          const selected = strings(state.data.target_roles);
          mount.innerHTML = suggestions.map((suggestion) => {
            const category = String(suggestion.category || '').trim();
            const added = selectedRoleCoversSuggestion(selected, category);
            const matched = strings(suggestion.matched_skills).join(', ');
            return `<div class="jb-onboarding__role-suggestion"><span><strong>${escapeHtml(category)}</strong><small>Based on ${escapeHtml(matched)}</small></span><button type="button" data-add-suggested-role="${escapeHtml(category)}" ${added ? 'disabled' : ''}>${added ? 'Added' : 'Add'}</button></div>`;
          }).join('');
          status.textContent = 'These categories share skills with your profile and can surface more relevant jobs.';
        } catch (error) {
          if (requestId === roleSuggestionRequest) status.textContent = error?.message || 'Category suggestions could not be loaded.';
        }
      }, delay);
    }

    const phoneCountrySelect = form.elements.phone_region;
    const phoneNumberInput = form.elements.phone;
    let phoneValidationTask = null;

    function preferredPhoneRegion() {
      const saved = user.phone_region || user.profile?.phone_region;
      if (saved) return String(saved).toUpperCase();
      const locale = String(global.navigator?.language || '').split('-').pop().toUpperCase();
      return state.phoneCountries.some((country) => country.region === locale) ? locale : '';
    }

    function updatePhoneMaxLength() {
      const country = state.phoneCountries.find((item) => item.region === phoneCountrySelect.value);
      const lengths = Array.isArray(country?.possible_lengths) ? country.possible_lengths.map(Number).filter(Number.isFinite) : [];
      phoneNumberInput.maxLength = lengths.length ? Math.max(...lengths) : 15;
    }

    function applyPhoneValue(rawValue) {
      if (state.phoneEdited || !rawValue || !state.phoneCountries.length) return;
      const preferred = preferredPhoneRegion();
      const parts = parsedPhoneParts(rawValue, state.phoneCountries, preferred);
      if (!parts) return;
      const country = state.phoneCountries.find((item) => item.region === parts.region)
        || state.phoneCountries.find((item) => item.region === phoneCountrySelect.value)
        || state.phoneCountries[0];
      if (!country) return;
      phoneCountrySelect.value = country.region;
      updatePhoneMaxLength();
      phoneNumberInput.value = parts.number.slice(0, phoneNumberInput.maxLength || 15);
      state.data.phone = phoneNumberInput.value;
    }

    function renderPhoneCountries() {
      const countries = state.phoneCountries;
      phoneCountrySelect.innerHTML = countries.map((country) => {
        const callingCode = String(country.calling_code || '').trim();
        const label = `${countryFlag(country.region)} ${callingCode} ${country.name}`;
        return `<option value="${escapeHtml(country.region)}">${escapeHtml(label)}</option>`;
      }).join('');
      if (!countries.length) {
        phoneCountrySelect.innerHTML = '<option value="">Country list unavailable</option>';
        return;
      }
      const preferred = preferredPhoneRegion();
      phoneCountrySelect.value = countries.some((country) => country.region === preferred) ? preferred : countries[0].region;
      updatePhoneMaxLength();
      const initialPhone = state.pendingParsedPhone || state.data.phone;
      if (initialPhone) applyPhoneValue(initialPhone);
    }

    async function loadPhoneCountries() {
      try {
        const body = await requestJson('/onboarding/phone-countries');
        state.phoneCountries = Array.isArray(body?.countries)
          ? body.countries.filter((country) => country?.region && country?.name && country?.calling_code)
              .map((country) => ({ ...country, region: String(country.region).toUpperCase() }))
          : [];
        renderPhoneCountries();
      } catch (error) {
        phoneCountrySelect.innerHTML = '<option value="">Country list unavailable</option>';
        showMessage(error?.message || 'Phone country options could not be loaded.', 'error');
      }
    }

    async function validatePhone() {
      const region = phoneCountrySelect.value;
      const number = phoneNumberInput.value.replace(/\D/g, '');
      phoneNumberInput.value = number;
      state.data.phone = number;
      if (!number) {
        clearFieldErrors('phone');
        state.phoneValidation = { key: `${region}:`, valid: true, e164: null };
        return { valid: true, e164: null, region: '', number: '' };
      }
      const country = state.phoneCountries.find((item) => item.region === region);
      if (!country) {
        setFieldError('phone', 'Choose a country code to validate this number.');
        return { valid: false };
      }
      const lengths = Array.isArray(country.possible_lengths) ? country.possible_lengths.map(Number).filter(Number.isInteger) : [];
      if (lengths.length && !lengths.includes(number.length)) {
        const expected = lengths.length === 1 ? `${lengths[0]} digits` : `${lengths.join(' or ')} digits`;
        setFieldError('phone', `Enter a ${expected} phone number for ${country.name}.`);
        state.phoneValidation = null;
        return { valid: false };
      }
      const key = `${region}:${number}`;
      if (state.phoneValidation?.key === key && state.phoneValidation.valid) {
        return { valid: true, e164: state.phoneValidation.e164, region, number };
      }
      if (phoneValidationTask?.key === key) return phoneValidationTask.promise;
      const promise = (async () => {
        try {
          const result = await requestJson('/onboarding/validate-phone', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ region, number }),
          });
          if (`${phoneCountrySelect.value}:${phoneNumberInput.value.replace(/\D/g, '')}` !== key) return { valid: false, stale: true };
          if (result?.valid !== true || !result?.e164) {
            setFieldError('phone', result?.message || `Enter a valid phone number for ${country.name}.`);
            state.phoneValidation = { key, valid: false };
            return { valid: false };
          }
          clearFieldErrors('phone');
          state.phoneValidation = { key, valid: true, e164: result.e164 };
          return { valid: true, e164: result.e164, region, number };
        } catch (error) {
          if (`${phoneCountrySelect.value}:${phoneNumberInput.value.replace(/\D/g, '')}` !== key) return { valid: false, stale: true };
          setFieldError('phone', error?.message || 'Phone number could not be validated. Try again.');
          state.phoneValidation = null;
          return { valid: false };
        } finally {
          if (phoneValidationTask?.key === key) phoneValidationTask = null;
        }
      })();
      phoneValidationTask = { key, promise };
      return promise;
    }

    function pickerMarkup({ key, label, placeholder, hint, kind }) {
      const requestType = kind === 'role' ? 'category' : kind === 'skill' ? 'skill' : 'location';
      return `
        <fieldset class="jb-onboarding__chip-field" data-list="${key}">
          ${isLocationPicker(key) ? '<legend>Locations</legend>' : `<legend>${escapeHtml(label)}</legend>`}
          <div class="jb-onboarding__chips" aria-label="Selected ${escapeHtml(label.toLowerCase())}" aria-live="polite"></div>
          <div class="jb-onboarding__picker">
            <label class="jb-onboarding__picker-search"><span class="jb-onboarding__sr-only">Search ${escapeHtml(label.toLowerCase())}</span>
              <input type="search" data-picker-search="${key}" role="combobox" aria-autocomplete="list" aria-expanded="false" aria-controls="jb-options-${key}" aria-describedby="jb-${key}-error" autocomplete="off" maxlength="100" placeholder="${escapeHtml(placeholder)}">
            </label>
            <div class="jb-onboarding__picker-context" data-picker-context="${key}" hidden></div>
            <div class="jb-onboarding__picker-options" id="jb-options-${key}" data-picker-options="${key}" role="listbox" aria-label="${escapeHtml(label)}" hidden></div>
            <div class="jb-onboarding__picker-status" data-picker-status="${key}" role="status" aria-live="polite"></div>
            <div class="jb-onboarding__request" data-request-panel="${key}" hidden>
              <label><span>Suggest a ${requestType} for admin review</span>
                <input type="text" data-request-input="${key}" maxlength="120" placeholder="${escapeHtml(hint)}" required>
              </label>
              <div><button type="button" data-submit-request="${key}">Submit suggestion</button><button type="button" data-cancel-request="${key}">Cancel</button></div>
              <p data-request-status="${key}" role="status" aria-live="polite"></p>
            </div>
          </div>
          ${isLocationPicker(key) ? `<button class="jb-onboarding__worldwide-choice" type="button" data-select-worldwide="${key}">Anywhere in the World</button>` : ''}
          <small class="jb-onboarding__field-error" data-field-error="${key}" id="jb-${key}-error" role="alert" hidden></small>
        </fieldset>`;
    }

    function renderChips() {
      const host = root.querySelector('.jb-onboarding__lists');
      const pickerFields = [...LIST_FIELDS, ...MODE_LOCATION_FIELDS];
      const ordinaryFields = LIST_FIELDS.map((field) => pickerMarkup(field)).join('');
      const modeCards = MODE_LOCATION_FIELDS.map(({ key, mode, ...field }) => `
        <section class="jb-onboarding__mode-card" data-mode-card="${escapeHtml(mode)}" aria-labelledby="jb-mode-${key}-title">
          <label class="jb-onboarding__mode-toggle" id="jb-mode-${key}-title">
            <input type="checkbox" name="work_modes" value="${escapeHtml(mode)}" aria-describedby="jb-work-modes-error jb-${key}-error">
            <span>${escapeHtml(mode)}</span>
          </label>
          ${mode === 'Hybrid' ? `<label class="jb-onboarding__same-locations" data-hybrid-location-copy hidden><input type="checkbox" name="hybrid_includes_onsite_locations"><span>Include On-site locations in Hybrid</span></label>` : ''}
          <div class="jb-onboarding__mode-location-panel" data-mode-location-panel="${escapeHtml(mode)}" hidden>
            ${pickerMarkup({ key, ...field })}
          </div>
        </section>`).join('');
      host.innerHTML = `${ordinaryFields}
        <section class="jb-onboarding__role-suggestions" data-role="role-suggestions" hidden>
          <div><strong>Suggested categories from your skills</strong><p data-role="role-suggestions-status" role="status" aria-live="polite"></p></div>
          <div class="jb-onboarding__role-suggestions-list" data-role="role-suggestions-list"></div>
        </section>
        <div class="jb-onboarding__mode-cards" data-work-mode-cards>
          <div class="jb-onboarding__mode-cards-heading"><h3>Preferred work modes <span class="jb-onboarding__required" aria-hidden="true">*</span></h3><p>Select a mode, then choose where you want to work in that mode.</p></div>
          <small class="jb-onboarding__field-error" data-field-error="work_modes" id="jb-work-modes-error" role="alert" hidden></small>
          <div class="jb-onboarding__mode-card-grid">${modeCards}</div>
        </div>`;
      pickerFields.forEach(({ key }) => updatePicker(key));
      syncModeLocationControls();
    }

    function syncModeLocationControls() {
      MODE_LOCATION_FIELDS.forEach(({ key, mode }) => {
        const selected = state.data.work_modes.includes(mode);
        const card = root.querySelector(`[data-mode-card="${mode}"]`);
        if (!card) return;
        const checkbox = card.querySelector('input[name="work_modes"]');
        const panel = card.querySelector('[data-mode-location-panel]');
        if (checkbox) checkbox.checked = selected;
        if (panel) panel.hidden = !selected;
        if (mode === 'Hybrid') {
          const copyControl = card.querySelector('[data-hybrid-location-copy]');
          const copyCheckbox = card.querySelector('input[name="hybrid_includes_onsite_locations"]');
          const onsiteSelected = state.data.work_modes.includes('On-site');
          if (state.data.hybrid_includes_onsite_locations && (!onsiteSelected || !selected)) {
            state.data.hybrid_includes_onsite_locations = false;
            state.data.hybrid_excluded_onsite_locations = [];
          }
          if (copyControl) copyControl.hidden = !selected || !onsiteSelected;
          if (copyCheckbox) copyCheckbox.checked = state.data.hybrid_includes_onsite_locations;
        }
      });
      MODE_LOCATION_FIELDS.forEach(({ key }) => updatePicker(key));
    }

    function updatePicker(key) {
      const picker = pickers[key];
      const field = root.querySelector(`[data-list="${key}"]`);
      if (!picker || !field) return;
      const search = field.querySelector('[data-picker-search]');
      const options = field.querySelector('[data-picker-options]');
      const status = field.querySelector('[data-picker-status]');
      const context = field.querySelector('[data-picker-context]');
      search.setAttribute('aria-expanded', String(picker.opened));
      options.hidden = !picker.opened;
      context.hidden = !picker.opened || !isLocationPicker(key) || picker.trail.length === 0;
      context.innerHTML = context.hidden ? '' : `<button type="button" data-location-up="${key}" aria-label="Go up one location level">← ${escapeHtml(picker.trail.map((item) => item.label).join(' / '))}</button>`;

      const fieldInfo = pickerFieldInfo(key);
      const items = picker.items.filter((item) => !(fieldInfo?.kind === 'role' && String(item.label || '').trim().toLocaleLowerCase() === 'other'));
      const selectedValuesForPicker = selectedValues(key);
      const selected = new Set(selectedValuesForPicker.map((value) => value.toLowerCase()));
      const visible = items.filter((item) => {
        const value = taxonomyValue(item, fieldInfo.kind);
        return value && !selected.has(value.toLowerCase());
      }).slice(0, 30);
      picker.renderedItems = visible;
      const optionMarkup = visible.map((item, visibleIndex) => {
        const value = taxonomyValue(item, fieldInfo.kind);
        const path = optionPath(item);
        return `<div class="jb-onboarding__option-row">
          <button type="button" role="option" aria-selected="false" data-select-option="${visibleIndex}" data-option-key="${key}"><span>${escapeHtml(item.label || value)}</span>${path && path !== item.label ? `<small>${escapeHtml(path)}</small>` : ''}</button>
          ${isLocationPicker(key) && item.has_children && item.id != null ? `<button class="jb-onboarding__option-expand" type="button" data-expand-option="${visibleIndex}" data-option-key="${key}" aria-label="Expand ${escapeHtml(item.label)}">›</button>` : ''}
        </div>`;
      }).join('');
      const query = picker.query.trim();
      const other = query && !picker.loading && !hasExactTaxonomyOption(items, query, fieldInfo.kind)
        ? `<button class="jb-onboarding__other-option" type="button" data-open-request="${key}">Other · Suggest “${escapeHtml(query)}” for admin review</button>`
        : '';
      options.innerHTML = optionMarkup + other;
      if (picker.loading) status.textContent = 'Searching…';
      else if (picker.error) status.textContent = 'Catalog suggestions could not be loaded.';
      else if (isLocationPicker(key) && !query && !picker.parent) status.textContent = 'Type a country, state, or city to search, or choose Anywhere in the World.';
      else if (!query && !isLocationPicker(key)) status.textContent = `Showing a few suggestions. Type to search the full ${key === 'skills' ? 'skills' : 'category'} catalog.`;
      else if (query) status.textContent = `Showing up to ${key === 'skills' ? 30 : 24} matches at a time. Type more to find additional results.`;
      else status.textContent = '';
      field.querySelector('.jb-onboarding__chips').innerHTML = selectedValuesForPicker.map((value, index) => `<span class="jb-onboarding__chip">${escapeHtml(value)}<button type="button" data-remove="${key}" data-index="${index}" aria-label="Remove ${escapeHtml(value)}">×</button></span>`).join('');
    }

    function scheduleOptions(key, query = '', delay = 250) {
      const picker = pickers[key];
      if (!picker) return;
      if (isLocationPicker(key) && !String(query || '').trim() && !picker.parent) {
        clearTimeout(picker.timer);
        picker.controller?.abort();
        picker.controller = null;
        picker.query = '';
        picker.loading = false;
        picker.error = '';
        picker.items = [];
        picker.renderedItems = [];
        picker.opened = false;
        updatePicker(key);
        return;
      }
      clearTimeout(picker.timer);
      picker.controller?.abort();
      picker.controller = null;
      const requestId = ++picker.requestId;
      picker.query = query;
      picker.loading = Boolean(query);
      picker.error = '';
      picker.items = [];
      picker.renderedItems = [];
      picker.opened = true;
      updatePicker(key);
      picker.timer = setTimeout(() => { void loadOptions(key, requestId); }, delay);
    }

    async function loadOptions(key, requestId) {
      const picker = pickers[key];
      if (!picker || requestId !== picker.requestId) return;
      const fieldInfo = pickerFieldInfo(key);
      const controller = typeof AbortController === 'function' ? new AbortController() : null;
      picker.controller = controller;
      picker.loading = true;
      picker.error = '';
      updatePicker(key);
      const params = new URLSearchParams({ kind: fieldInfo.kind, q: picker.query, limit: key === 'skills' ? '30' : '24' });
      if (picker.parent?.id != null) params.set('parent_id', String(picker.parent.id));
      try {
        if (fieldInfo.kind === 'location' && window.JobBeeperLocationCatalog) {
          try {
            await window.JobBeeperLocationCatalog.load(client);
            if (requestId !== picker.requestId) return;
            picker.items = window.JobBeeperLocationCatalog.search(picker.query, 24, picker.parent?.id);
          } catch {
            const response = await client.request(`/profile-taxonomy/options?${params.toString()}`, controller ? { signal: controller.signal } : {});
            let body = null;
            try { body = await response.json(); } catch (_) { throw new Error('Invalid options response'); }
            if (response.ok === false) throw new Error(apiErrorMessage(body, response));
            picker.items = Array.isArray(body?.items) ? body.items.slice(0, 30) : [];
          }
        } else {
          const response = await client.request(`/profile-taxonomy/options?${params.toString()}`, controller ? { signal: controller.signal } : {});
          let body = null;
          try { body = await response.json(); } catch (_) { throw new Error('Invalid options response'); }
          if (response.ok === false) throw new Error(apiErrorMessage(body, response));
          picker.items = Array.isArray(body?.items) ? body.items.slice(0, 30) : [];
        }
        if (requestId !== picker.requestId) return;
        picker.error = '';
      } catch (error) {
        if (requestId !== picker.requestId || error?.name === 'AbortError') return;
        picker.items = [];
        picker.error = error?.message || 'Options unavailable';
      } finally {
        if (requestId === picker.requestId) {
          picker.loading = false;
          picker.controller = null;
          updatePicker(key);
        }
      }
    }

    function chooseOption(key, item) {
      if (!item) return;
      const info = pickerFieldInfo(key);
      const value = taxonomyValue(item, info?.kind);
      if (!value) return;
      if (isLocationPicker(key) && value === WORLDWIDE_LOCATION) {
        setSelectedValues(key, [WORLDWIDE_LOCATION]);
      } else {
        const current = selectedValues(key);
        setSelectedValues(key, mergeUnique(current.filter((entry) => !(isLocationPicker(key) && entry === WORLDWIDE_LOCATION)), [value]));
      }
      if (key === 'skills' || key === 'target_roles') scheduleRoleSuggestions();
      clearFieldErrors(key);
      const input = root.querySelector(`[data-picker-search="${key}"]`);
      input.value = '';
      scheduleOptions(key, '', 0);
      input.focus();
    }

    function expandLocation(key, item) {
      if (!item) return;
      const picker = pickers[key];
      picker.trail.push(item);
      picker.parent = item;
      picker.query = '';
      const search = root.querySelector(`[data-picker-search="${key}"]`);
      search.value = '';
      scheduleOptions(key, '', 0);
      search.focus();
    }

    function updateReview() {
      updateDataFromForm();
      const phoneCountry = state.phoneCountries.find((item) => item.region === phoneCountrySelect.value);
      const phoneDisplay = state.phoneValidation?.e164 || (state.data.phone ? `${phoneCountry?.calling_code || ''} ${state.data.phone}`.trim() : 'Not provided');
      const rows = [
        ['Name', state.data.name], ['Phone', phoneDisplay],
        ['Resume', state.resumeFile?.name || 'Not selected'], ['Job categories', state.data.target_roles.join(', ') || 'None added'],
        ['Skills', state.data.skills.join(', ') || 'None added'],
        ['Experience', state.data.candidate_experience_years === '' ? 'Not provided' : `${state.data.candidate_experience_years} years`],
        ['Work modes', state.data.work_modes.join(', ') || 'None selected'],
        ...state.data.work_modes.map((mode) => [`${mode} locations`, state.data.work_mode_locations[mode].join(', ') || 'None selected']),
      ];
      root.querySelector('[data-role="review"]').innerHTML = rows.map(([label, value]) => `<div><dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd></div>`).join('');
      const evidenceList = root.querySelector('[data-role="career-evidence-review"]');
      const evidenceRows = ['resume', 'linkedin'].flatMap((source) =>
        state.careerEvidence[source].map((item, index) => ({ source, index, item })),
      );
      evidenceList.innerHTML = evidenceRows.length ? evidenceRows.map(({ source, index, item }) =>
        `<label class="career-evidence-item"><input type="checkbox" data-onboarding-evidence-source="${source}" data-onboarding-evidence-index="${index}" checked> <strong>${escapeHtml(item.kind.replaceAll('_', ' '))} · ${source === 'resume' ? 'Resume' : 'LinkedIn'} · ${escapeHtml(item.source_ref || 'Extracted detail')}</strong><p>${escapeHtml(item.text)}</p></label>`
      ).join('') : '<p class="jb-onboarding__subheading">No additional career evidence was detected. You can add documents later from Resume.</p>';
    }

    function goTo(step, { focusHeading = true } = {}) {
      state.step = step;
      if (step === 1) void window.JobBeeperLocationCatalog?.load(client).catch(() => {});
      if (step === 1) scheduleRoleSuggestions(0);
      root.querySelectorAll('[data-panel]').forEach((panel) => { panel.hidden = Number(panel.dataset.panel) !== step; });
      root.querySelectorAll('[data-step-label]').forEach((item) => {
        const index = Number(item.dataset.stepLabel);
        if (index === step) item.setAttribute('aria-current', 'step'); else item.removeAttribute('aria-current');
        item.classList.toggle('is-complete', index < step);
      });
      root.querySelectorAll('[data-action="back"]').forEach((button) => { button.hidden = step === 0; });
      root.querySelectorAll('[data-action="next"]').forEach((button) => { button.hidden = step === 2; });
      root.querySelectorAll('[data-action="submit"]').forEach((button) => { button.hidden = step !== 2; });
      const footerNav = root.querySelector('[data-footer-nav]');
      if (footerNav) footerNav.hidden = step !== 1;
      showMessage('');
      if (step === 2) updateReview();
      if (focusHeading) root.querySelector(`[data-panel="${step}"] h2`).focus?.();
    }

    function mergeSuggestions(source, suggestions = {}) {
      const suggestedName = typeof suggestions.name === 'string' ? properCaseName(suggestions.name) : '';
      if (suggestedName && !state.nameEdited) {
        state.data.name = suggestedName;
        form.elements.name.value = suggestedName;
      }
      const suggestedPhone = typeof suggestions.phone === 'string' ? suggestions.phone.trim() : '';
      if (suggestedPhone && !state.phoneEdited) {
        state.pendingParsedPhone = suggestedPhone;
        applyPhoneValue(suggestedPhone);
      }
      const incoming = {
        target_roles: roleLabels(suggestions.target_roles),
        skills: strings(suggestions.skills),
        certifications: strings(suggestions.certifications),
      };
      suggestionFields.forEach((field) => {
        if (source === 'resume') {
          // A newly selected resume replaces prior resume/profile suggestions.
          // Keep suggestions from the separately uploaded LinkedIn export.
          manualSuggestions[field].clear();
          state.data[field] = mergeUnique(suggestionSources.linkedin[field], incoming[field]);
          suggestionSources.resume[field] = incoming[field];
          return;
        }
        const previousSourceValues = new Set(suggestionSources[source][field].map(normalizedTaxonomyValue));
        const protectedValues = new Set([
          ...manualSuggestions[field],
          ...suggestionSources[source === 'resume' ? 'linkedin' : 'resume'][field].map(normalizedTaxonomyValue),
        ]);
        state.data[field] = state.data[field].filter((value) => {
          const normalized = normalizedTaxonomyValue(value);
          return !previousSourceValues.has(normalized) || protectedValues.has(normalized);
        });
        state.data[field] = mergeUnique(state.data[field], incoming[field]);
        suggestionSources[source][field] = incoming[field];
      });
      renderChips();
    }

    function queueUpload(kind, file, version) {
      const isResume = kind === 'resume';
      if (!file) return Promise.resolve();
      const allowed = isResume ? /\.(pdf|docx)$/i : /\.zip$/i;
      if (!allowed.test(file.name)) {
        const message = isResume ? 'Choose a PDF or DOCX resume.' : 'Choose the ZIP downloaded from LinkedIn.';
        setFieldError(isResume ? 'resume' : 'linkedin', message);
        showMessage('');
        return Promise.resolve();
      }
      const maxBytes = isResume ? 5 * 1024 * 1024 : 20 * 1024 * 1024;
      if (file.size > maxBytes) {
        const message = isResume ? 'The selected resume is larger than 5 MB.' : 'The selected LinkedIn export is larger than 20 MB.';
        setFieldError(isResume ? 'resume' : 'linkedin', message);
        showMessage('');
        return Promise.resolve();
      }
      setFieldError(isResume ? 'resume' : 'linkedin', '');
      const queued = state.pendingParses > 0;
      state.pendingParses += 1;
      if (isResume) {
        state.pendingResumeParses += 1;
        setResumeParseProgress(true, queued);
      }
      showMessage(state.pendingParses > 1 ? `${isResume ? 'Resume' : 'LinkedIn export'} queued for parsing…` : (isResume ? 'Parsing resume…' : 'Importing LinkedIn profile…'), 'loading');
      const task = state.parseQueue.catch(() => {}).then(async () => {
        const data = new FormData();
        data.append('file', file, file.name);
        if (isResume) setResumeParseProgress(true);
        showMessage(isResume ? 'Parsing resume…' : 'Importing LinkedIn profile…', 'loading');
        try {
          const result = await requestJson(`/onboarding/${kind}`, { method: 'POST', body: data });
          if (state.destroyed) return;
          if (!result || typeof result !== 'object' || !result.suggestions) throw new Error('The parser returned an unexpected response.');
          if (version !== state.uploadVersions[kind]) return;
          mergeSuggestions(kind, result.suggestions);
          state.careerEvidence[kind] = Array.isArray(result.career_evidence) ? result.career_evidence : [];
          if (isResume && version === state.uploadVersions.resume) state.resumeReviewed = true;
          if (!isResume) state.linkedinImported = true;
          clearFieldErrors(isResume ? 'resume' : 'linkedin');
          showMessage(isResume ? 'Resume parsed. Review and edit the suggestions in the next step.' : 'LinkedIn profile imported. Review the added suggestions.', 'success');
        } catch (error) {
          if (state.destroyed) return;
          const message = error?.message || `Unable to process the ${isResume ? 'resume' : 'LinkedIn export'}. Please try again.`;
          if (isResume && version === state.uploadVersions.resume) {
            state.resumeReviewed = false;
          }
          setFieldError(isResume ? 'resume' : 'linkedin', message);
          showMessage('');
        } finally {
          state.pendingParses = Math.max(0, state.pendingParses - 1);
          if (isResume) {
            state.pendingResumeParses = Math.max(0, state.pendingResumeParses - 1);
            setResumeParseProgress(state.pendingResumeParses > 0);
          }
          if (state.pendingParses === 0 && !state.busy) root.removeAttribute('aria-busy');
        }
      });
      state.parseQueue = task.catch(() => {});
      return task;
    }

    form.elements.name.value = state.data.name;
    form.elements.phone.value = state.data.phone;
    form.elements.candidate_experience_years.value = state.data.candidate_experience_years === '' ? '' : String(state.data.candidate_experience_years);
    renderChips();
    void loadPhoneCountries();

    root.addEventListener('change', (event) => {
      const input = event.target;
      if (input.matches('[data-file="resume"]')) {
        state.resumeFile = input.files?.[0] || null;
        input.value = '';
        state.resumeReviewed = false;
        if (!state.resumeFile) state.careerEvidence.resume = [];
        const version = ++state.uploadVersions.resume;
        root.querySelector('#jb-resume-file-name').textContent = state.resumeFile?.name || 'No resume selected';
        if (!state.resumeFile) setFieldError('resume', '');
        if (state.resumeFile) void queueUpload('resume', state.resumeFile, version);
      } else if (input.matches('[data-file="linkedin"]')) {
        state.linkedinFile = input.files?.[0] || null;
        input.value = '';
        if (!state.linkedinFile) state.careerEvidence.linkedin = [];
        const version = ++state.uploadVersions.linkedin;
        root.querySelector('#jb-linkedin-file-name').textContent = state.linkedinFile?.name || 'No export selected';
        if (!state.linkedinFile) setFieldError('linkedin', '');
        if (state.linkedinFile) void queueUpload('linkedin', state.linkedinFile, version);
      } else if (input.name === 'work_modes') {
        updateDataFromForm();
        if (!input.checked) {
          if (input.value === 'On-site' && state.data.hybrid_includes_onsite_locations) {
            removeOnsiteLocationsFromHybrid(state.data.work_mode_locations['On-site'] || []);
          }
          state.data.work_mode_locations[input.value] = [];
          const modeField = MODE_LOCATION_FIELDS.find((field) => field.mode === input.value);
          if (modeField) updatePicker(modeField.key);
          if (input.value === 'Hybrid' || input.value === 'On-site') {
            state.data.hybrid_includes_onsite_locations = false;
            state.data.hybrid_excluded_onsite_locations = [];
          }
          if (input.value === 'Remote') state.data.remote_worldwide = false;
        }
        syncModeLocationControls();
        clearFieldErrors('work_modes');
        const modeField = MODE_LOCATION_FIELDS.find((field) => field.mode === input.value);
        if (!state.data.work_modes.includes(input.value)) clearFieldErrors(modeField?.key || '');
      } else if (input.matches('input[name="hybrid_includes_onsite_locations"]')) {
        enableHybridOnsiteLocations(input.checked);
      } else if (input === phoneCountrySelect) {
        state.phoneEdited = true;
        state.phoneValidation = null;
        updatePhoneMaxLength();
        clearFieldErrors('phone');
      }
    });

    root.addEventListener('focusin', (event) => {
      const search = event.target.closest('[data-picker-search]');
      if (search && !pickers[search.dataset.pickerSearch].opened) {
        const key = search.dataset.pickerSearch;
        scheduleOptions(key, search.value, search.value ? 250 : 0);
      }
    });

    root.addEventListener('input', (event) => {
      if (event.target === form.elements.name) {
        state.nameEdited = true;
        clearFieldErrors('name');
      }
      if (event.target === phoneNumberInput) {
        state.phoneEdited = true;
        phoneNumberInput.value = phoneNumberInput.value.replace(/\D/g, '').slice(0, phoneNumberInput.maxLength || 15);
        state.phoneValidation = null;
        clearFieldErrors('phone');
      }
      if (event.target === form.elements.candidate_experience_years) clearFieldErrors('candidate_experience_years');
      const search = event.target.closest('[data-picker-search]');
      if (search) {
        scheduleOptions(search.dataset.pickerSearch, search.value, search.value ? 250 : 0);
      }
    });

    phoneNumberInput.addEventListener('blur', () => {
      if (phoneNumberInput.value.trim()) void validatePhone();
    });

    root.addEventListener('click', async (event) => {
      const action = event.target.closest('button')?.dataset.action;
      if (action === 'linkedin-help') { openLinkedInGuide(event.target.closest('button')); return; }
      if (action === 'back') goTo(Math.max(0, state.step - 1));
      if (action === 'cancel') {
        const cancelButtons = [...root.querySelectorAll('[data-action="cancel"]')];
        cancelButtons.forEach((button) => { button.disabled = true; });
        try {
          if (typeof onCancel !== 'function') throw new Error('Sign-in could not be opened. Please try again.');
          await onCancel();
        } catch (error) {
          cancelButtons.forEach((button) => { button.disabled = false; });
          showMessage(error?.message || 'Could not cancel setup. Please try again.');
        }
        return;
      }
      if (action === 'next') {
        updateDataFromForm();
        if (state.step === 0) {
          const invalidName = !state.data.name;
          const invalidResume = !state.resumeFile || !state.resumeReviewed || state.pendingParses > 0;
          setFieldError('name', invalidName ? 'Enter your name to continue.' : '');
          setFieldError('resume', invalidResume
            ? (state.pendingParses ? 'Wait for the resume to finish parsing.' : 'Upload a resume and wait for parsing to finish.')
            : '');
          const phoneCheck = await validatePhone();
          if (invalidName || invalidResume || !phoneCheck.valid) {
            if (invalidName) form.elements.name.focus();
            else if (invalidResume) root.querySelector('[data-file="resume"]').focus();
            else phoneNumberInput.focus();
            return;
          }
          if (state.pendingParses) {
            showMessage('Please wait for the selected files to finish parsing.', 'loading');
            return;
          }
        } else if (state.step === 1) {
          const firstInvalid = validatePreferencesStep();
          if (firstInvalid) { focusPreferencesError(firstInvalid); return; }
        }
        goTo(Math.min(2, state.step + 1));
      }
      const remove = event.target.closest('[data-remove]');
      if (remove) {
        const list = remove.dataset.remove;
        const values = selectedValues(list);
        setSelectedValues(list, values.filter((_, index) => index !== Number(remove.dataset.index)));
        clearFieldErrors(list);
        updatePicker(list);
        if (list === 'skills' || list === 'target_roles') scheduleRoleSuggestions();
      }
      const suggestedRole = event.target.closest('[data-add-suggested-role]');
      if (suggestedRole) {
        const role = suggestedRole.dataset.addSuggestedRole;
        setSelectedValues('target_roles', mergeUnique(state.data.target_roles, [role]));
        clearFieldErrors('target_roles');
        updatePicker('target_roles');
        scheduleRoleSuggestions(0);
        return;
      }
      const other = event.target.closest('[data-open-request]');
      if (other) {
        const key = other.dataset.openRequest;
        const field = root.querySelector(`[data-list="${key}"]`);
        const panel = field?.querySelector('[data-request-panel]');
        const requestInput = field?.querySelector('[data-request-input]');
        const search = field?.querySelector('[data-picker-search]');
        if (panel && requestInput) {
          requestInput.value = search?.value.trim() || pickers[key]?.query || '';
          panel.hidden = false;
          field.querySelector('[data-request-status]').textContent = '';
          requestInput.focus();
        }
        return;
      }
      const requestSubmit = event.target.closest('[data-submit-request]');
      if (requestSubmit) {
        const key = requestSubmit.dataset.submitRequest;
        const info = pickerFieldInfo(key);
        const field = root.querySelector(`[data-list="${key}"]`);
        const requestInput = field.querySelector('[data-request-input]');
        const status = field.querySelector('[data-request-status]');
        const label = requestInput.value.trim().replace(/\s+/g, ' ');
        if (!label) { requestInput.focus(); return; }
        requestSubmit.disabled = true;
        status.textContent = 'Sending suggestion…';
        try {
          const result = await requestJson('/profile-taxonomy/requests', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ kind: info.kind, label }),
          });
          const normalized = label;
          setSelectedValues(key, mergeUnique(selectedValues(key), [normalized]));
          clearFieldErrors(key);
          field.querySelector('[data-request-panel]').hidden = true;
          requestInput.value = '';
          const search = field.querySelector('[data-picker-search]');
          search.value = '';
          scheduleOptions(key, '', 0);
          showMessage(result.request?.duplicate ? 'This suggestion is already awaiting review.' : 'Added to your profile and sent to the admin for review.', 'success');
        } catch (error) {
          status.textContent = error.message || 'Suggestion could not be sent.';
        } finally {
          requestSubmit.disabled = false;
        }
        return;
      }
      const cancelRequest = event.target.closest('[data-cancel-request]');
      if (cancelRequest) {
        const field = root.querySelector(`[data-list="${cancelRequest.dataset.cancelRequest}"]`);
        field.querySelector('[data-request-panel]').hidden = true;
        return;
      }
      const selected = event.target.closest('[data-select-option]');
      if (selected) {
        const picker = pickers[selected.dataset.optionKey];
        chooseOption(selected.dataset.optionKey, picker?.renderedItems?.[Number(selected.dataset.selectOption)]);
      }
      const worldwide = event.target.closest('[data-select-worldwide]');
      if (worldwide) {
        chooseOption(worldwide.dataset.selectWorldwide, { label: WORLDWIDE_LOCATION, path: WORLDWIDE_LOCATION });
      }
      const expand = event.target.closest('[data-expand-option]');
      if (expand) {
        const picker = pickers[expand.dataset.optionKey];
        expandLocation(expand.dataset.optionKey, picker?.renderedItems?.[Number(expand.dataset.expandOption)]);
      }
      const locationUp = event.target.closest('[data-location-up]');
      if (locationUp) {
        const key = locationUp.dataset.locationUp;
        const picker = pickers[key];
        picker.trail.pop();
        picker.parent = picker.trail[picker.trail.length - 1] || null;
        picker.query = '';
        const search = root.querySelector(`[data-picker-search="${key}"]`);
        search.value = '';
        scheduleOptions(key, '', 0);
        search.focus();
      }
    });

    root.addEventListener('keydown', (event) => {
      const field = event.target.closest('[data-list]');
      const search = event.target.closest('[data-picker-search]');
      if (field && event.key === 'Escape' && field.querySelector('[data-picker-search]')?.getAttribute('aria-expanded') === 'true') {
        const input = field.querySelector('[data-picker-search]');
        const picker = pickers[input.dataset.pickerSearch];
        picker.opened = false;
        picker.controller?.abort();
        updatePicker(input.dataset.pickerSearch);
        input.focus();
        return;
      }
      if (search && event.key === 'ArrowDown') {
        const option = field?.querySelector('[role="option"]');
        if (option) { event.preventDefault(); option.focus(); }
        return;
      }
      if (search && event.key === 'Enter' && pickers[search.dataset.pickerSearch]?.opened) {
        const first = field?.querySelector('[role="option"]');
        if (first) {
          event.preventDefault();
          const picker = pickers[search.dataset.pickerSearch];
          chooseOption(search.dataset.pickerSearch, picker.renderedItems[Number(first.dataset.selectOption)]);
        } else if (search.value.trim()) {
          event.preventDefault();
          field?.querySelector('.jb-onboarding__other-option')?.click();
        }
        return;
      }
    });

    const closePickersOnOutsidePointer = (event) => {
      Object.entries(pickers).forEach(([key, picker]) => {
        const field = root.querySelector(`[data-list="${key}"]`);
        if (picker.opened) {
          const activePickerControls = field?.querySelectorAll(
            '.jb-onboarding__picker-search, [data-picker-options], [data-picker-context], [data-request-panel]'
          ) || [];
          if ([...activePickerControls].some((control) => control.contains(event.target))) return;
          picker.opened = false;
          picker.controller?.abort();
          updatePicker(key);
        }
        const requestPanel = field?.querySelector('[data-request-panel]');
        if (requestPanel && !field?.contains(event.target)) requestPanel.hidden = true;
      });
    };
    document.addEventListener('pointerdown', closePickersOnOutsidePointer, true);

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      updateDataFromForm();
      const firstInvalid = validatePreferencesStep();
      if (firstInvalid) {
        goTo(1);
        focusPreferencesError(firstInvalid);
        return;
      }
      if (!form.elements.resume_reviewed.checked) {
        setFieldError('resume_reviewed', 'Confirm that you reviewed the extracted details.');
        form.elements.resume_reviewed.focus();
        return;
      }
      clearFieldErrors('resume_reviewed');
      if (!state.resumeFile || !state.resumeReviewed || state.pendingParses) {
        goTo(0);
        if (state.pendingParses) {
          showMessage('Please wait for the selected files to finish parsing.', 'loading');
        } else {
          setFieldError('resume', 'A parsed resume is required to finish setup.');
          root.querySelector('[data-file="resume"]').focus();
        }
        return;
      }
      const phoneCheck = await validatePhone();
      if (!phoneCheck.valid) {
        goTo(0);
        phoneNumberInput.focus();
        return;
      }
      const payload = {
        name: state.data.name,
        // The onboarding endpoint validates region + national digits and persists its E.164 result.
        phone: phoneCheck.number || null,
        phone_region: phoneCheck.region || '',
        target_roles: state.data.target_roles,
        skills: state.data.skills,
        locations: legacyLocations(),
        work_mode_locations: Object.fromEntries(WORK_MODES.map((mode) => [mode, [...state.data.work_mode_locations[mode]]])),
        hybrid_includes_onsite_locations: state.data.hybrid_includes_onsite_locations,
        hybrid_excluded_onsite_locations: [...state.data.hybrid_excluded_onsite_locations],
        candidate_experience_years: state.data.candidate_experience_years === '' ? null : state.data.candidate_experience_years,
        work_modes: state.data.work_modes,
        remote_worldwide: state.data.work_mode_locations.Remote.length === 1
          && state.data.work_mode_locations.Remote[0] === WORLDWIDE_LOCATION,
        remote_only: state.data.work_modes.length === 1 && state.data.work_modes[0] === 'Remote',
        certifications: state.data.certifications,
        resume_reviewed: true,
        linkedin_profile_imported: state.linkedinImported,
        career_evidence_consent: form.elements.career_evidence_consent.checked,
        career_evidence: form.elements.career_evidence_consent.checked
          ? Object.fromEntries(['resume', 'linkedin'].map((source) => [source,
            state.careerEvidence[source].filter((_item, index) => root.querySelector(`[data-onboarding-evidence-source="${source}"][data-onboarding-evidence-index="${index}"]`)?.checked !== false),
          ]))
          : {},
      };
      setBusy(true, 'Saving your profile…');
      const submitButton = root.querySelector('[data-action="submit"]');
      const originalText = submitButton.textContent;
      submitButton.textContent = 'Saving…';
      try {
        const result = await requestJson('/onboarding/complete', { method: 'POST', body: JSON.stringify(payload), headers: { 'Content-Type': 'application/json' } });
        if (result?.complete !== true) throw new Error('Profile setup was not confirmed. Please try again.');
        showMessage('Your profile is ready.', 'success');
        if (typeof onComplete === 'function') await onComplete(result);
      } catch (error) {
        const message = error?.message || 'Unable to save your profile. Please try again.';
        if (/target role|job categor/i.test(message)) {
          goTo(1);
          setFieldError('target_roles', message);
          root.querySelector('[data-picker-search="target_roles"]').focus();
        } else if (/work mode/i.test(message)) {
          goTo(1);
          setFieldError('work_modes', message);
          root.querySelector('input[name="work_modes"]').focus();
        } else if (/location/i.test(message)) {
          goTo(1);
          const firstMode = state.data.work_modes[0] || WORK_MODES[0];
          const field = MODE_LOCATION_FIELDS.find((item) => item.mode === firstMode);
          setFieldError(field.key, message);
          root.querySelector(`[data-picker-search="${field.key}"]`).focus();
        } else if (/phone/i.test(message)) {
          goTo(0);
          setFieldError('phone', message);
          phoneNumberInput.focus();
        } else {
          showMessage(message);
        }
      } finally {
        setBusy(false);
        submitButton.textContent = originalText;
      }
    });

    goTo(0, { focusHeading: false });
    return {
      destroy() {
        state.destroyed = true;
        clearTimeout(roleSuggestionTimer);
        roleSuggestionRequest += 1;
        if (resumeParseHideTimer) window.clearTimeout(resumeParseHideTimer);
        resumeParseAnimation?.destroy();
        resumeParseAnimation = null;
        root.querySelector('.jb-onboarding')?.classList.remove('is-parsing-resume', 'has-resume-parse-animation');
        document.removeEventListener('pointerdown', closePickersOnOutsidePointer, true);
        Object.values(pickers).forEach((picker) => {
          clearTimeout(picker.timer);
          picker.controller?.abort();
        });
        root.replaceChildren();
      },
      getState() { return { ...state.data, resume_reviewed: state.resumeReviewed, linkedin_profile_imported: state.linkedinImported }; },
    };
  }

  global.JobBeeperOnboarding = Object.freeze({ mount, openLinkedInGuide });
}(window));

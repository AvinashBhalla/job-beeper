/**
 * Job Beeper — Opportunity Radar & Job Intelligence Workspace Engine
 * Production Workspace Architecture with 3-Way Theme System & Custom Accessible Popovers
 * WCAG AAA Contrast · Zero Gradients · Full Keyboard Accessibility
 */

(function () {
  'use strict';

  // =========================================================================
  // 1. API Resolution, Constants, State & SVG Icon Registry
  // =========================================================================
  const startupParams = new URLSearchParams(location.search);
  const requestedApi = startupParams.get('api');
  const hasClerkHandshake = startupParams.has('__clerk_db_jwt') || startupParams.has('__clerk_handshake');
  setPortalRoute(location.hash.slice(1) || history.state?.route || 'jobs', hasClerkHandshake);

  function setPortalRoute(route, preserveClerkHandshake = false) {
    const visibleUrl = preserveClerkHandshake ? `${location.pathname}${location.search}` : '/';
    history.replaceState({ route }, '', visibleUrl);
  }
  // API overrides are restricted to this dashboard's origin so login credentials
  // can never be sent to a URL supplied in a crafted query string.
  const API = window.JobBeeperAuth.resolveApiBase(requestedApi || '/api', window.location);
  const authClient = window.JobBeeperAuth.createClient({ apiBase: API, locationRef: window.location });

  const LEGACY_APPLIED_STORAGE_KEY = 'job_beeper_applied_jobs_v1';
  const legacyAppliedStorageKey = () => state.currentUser && state.currentUser.id ? `${LEGACY_APPLIED_STORAGE_KEY}_user_${state.currentUser.id}` : LEGACY_APPLIED_STORAGE_KEY;
  const LOCATION_FILTER_CACHE_KEY = 'job_beeper_location_filter_catalog_v2';
  const LOCATION_FILTER_CACHE_DB = 'job_beeper_filter_catalogs_v1';
  const LOCATION_FILTER_CACHE_STORE = 'catalogs';
  const LOCATION_FILTER_CACHE_INVALIDATION_KEY = `${LOCATION_FILTER_CACHE_KEY}_changed`;
  const LOCATION_FILTER_CACHE_TTL_MS = 6 * 60 * 60 * 1000;
  let locationOptionsRequestId = 0;
  let locationOptionsRequestController = null;
  let locationOptionsLoadedAt = 0;
  let locationOptionsLoadPending = false;
  let locationFilterCacheDbPromise = null;
  const THEME_STORAGE_KEY = 'job_beeper_theme';
  const SIDEBAR_COLLAPSED_STORAGE_KEY = 'job_beeper_sidebar_collapsed';

  const state = {
    jobs: [],
    feedPage: 1,
    feedPageSize: 20,
    pagination: null,
    selectedJobId: null,
    appliedJobs: [],
    config: null,
    summary: null,
    currentUser: null,
    isAdmin: false,
    sourceStatus: [],
    sourceStatusError: false,
    boardSchedulerStatus: null,
    discoveredBoards: [],
    globalCandidates: [],
    discoveredCompanies: [],
    activeSection: 'jobsSection',
    feedStatusBySection: { jobsSection: 'matched', hiringPostsSection: 'matched' },
    filters: {
      search: '',
      status: 'matched',
      roleCategory: [],
      experienceBand: '',
      locations: [],
      workModes: [],
      source: '',
      minScore: 0,
      maxAge: 72,
      sort: 'newest',
      alertableOnly: false,
    },
    isPolling: false,
    isStaticFallback: false,
    personalizationPending: false,
  };

  const tagInputs = {};
  const dropdowns = {};
  const activeDropdownInstances = [];
  const linkedinDetailRequests = new Set();
  let jobsFeedRequest;
  let jobsSearchTimer;
  let jobsFeedFilterTimer;
  let personalizationPollTimer;
  let personalizationPollCount = 0;
  let dailySummaryRequest;
  let signingOut = false;
  let appliedJobsReady;
  const careerEvidencePending = { resume: [], linkedin: [] };

  const SVG_ICONS = {
    briefcase: '<svg class="icon icon-sm" viewBox="0 0 24 24"><rect width="20" height="14" x="2" y="7" rx="2" ry="2"></rect><path d="M16 21V5a2 2 0 0 0-2-2h-4a2 2 0 0 0-2 2v16"></path></svg>',
    checkCircle: '<svg class="icon icon-sm" viewBox="0 0 24 24"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"></path><polyline points="22 4 12 14.01 9 11.01"></polyline></svg>',
    mapPin: '<svg class="icon icon-sm" viewBox="0 0 24 24"><path d="M20 10c0 6-8 12-8 12s-8-6-8-12a8 8 0 0 1 16 0Z"></path><circle cx="12" cy="10" r="3"></circle></svg>',
    graduationCap: '<svg class="icon icon-sm" viewBox="0 0 24 24"><path d="M22 10v6M2 10l10-5 10 5-10 5z"></path><path d="M6 12v5c3 3 9 3 12 0v-5"></path></svg>',
    clock: '<svg class="icon icon-sm" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 14 14"></polyline></svg>',
    arrowUpRight: '<svg class="icon icon-sm" viewBox="0 0 24 24"><line x1="7" x2="17" y1="17" y2="7"></line><polyline points="7 7 17 7 17 17"></polyline></svg>',
    rotateCw: '<svg class="icon icon-sm" viewBox="0 0 24 24"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"></path><path d="M3 3v5h5"></path><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"></path><path d="M16 21h5v-5"></path></svg>',
    x: '<svg class="icon icon-sm" viewBox="0 0 24 24"><line x1="18" x2="6" y1="6" y2="18"></line><line x1="6" x2="18" y1="6" y2="18"></line></svg>',
    copy: '<svg class="icon icon-sm" viewBox="0 0 24 24"><rect width="14" height="14" x="8" y="8" rx="2" ry="2"></rect><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"></path></svg>',
    check: '<svg class="icon icon-sm" viewBox="0 0 24 24"><polyline points="20 6 9 17 4 12"></polyline></svg>',
    trash: '<svg class="icon icon-sm" viewBox="0 0 24 24"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg>',
    monitor: '<svg class="icon icon-sm" viewBox="0 0 24 24"><rect width="20" height="14" x="2" y="3" rx="2"></rect><line x1="8" x2="16" y1="21" y2="21"></line><line x1="12" x2="12" y1="17" y2="21"></line></svg>',
    sun: '<svg class="icon icon-sm" viewBox="0 0 24 24"><circle cx="12" cy="12" r="5"></circle><line x1="12" y1="1" x2="12" y2="3"></line><line x1="12" y1="21" x2="12" y2="23"></line><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"></line><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"></line><line x1="1" y1="12" x2="3" y2="12"></line><line x1="21" y1="12" x2="23" y2="12"></line><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"></line><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"></line></svg>',
    moon: '<svg class="icon icon-sm" viewBox="0 0 24 24"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"></path></svg>',
  };

  const $ = id => document.getElementById(id);

  function initSidebarToggle() {
    const shell = document.querySelector('.app-shell');
    const toggle = $('sidebarToggle');
    if (!shell || !toggle) return;

    shell.querySelectorAll('.nav-link-item').forEach(link => {
      const label = link.querySelector('span:not(.nav-counter):not(.pulse-dot)')?.textContent.trim();
      if (label) link.setAttribute('aria-label', label);
    });

    let collapsed = false;
    try { collapsed = localStorage.getItem(SIDEBAR_COLLAPSED_STORAGE_KEY) === 'true'; } catch (_) { }
    const applyCollapsedState = value => {
      collapsed = Boolean(value);
      shell.classList.toggle('sidebar-collapsed', collapsed);
      const label = collapsed ? 'Expand sidebar' : 'Collapse sidebar';
      toggle.setAttribute('aria-label', label);
      toggle.setAttribute('title', label);
      toggle.setAttribute('aria-expanded', String(!collapsed));
      try { localStorage.setItem(SIDEBAR_COLLAPSED_STORAGE_KEY, String(collapsed)); } catch (_) { }
    };

    applyCollapsedState(collapsed);
    toggle.addEventListener('click', () => applyCollapsedState(!collapsed));
  }

  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, char => ({
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#39;',
    }[char]));
  }

  // =========================================================================
  // 2. Complete 3-Way Theme Management System (System / Light / Dark)
  // =========================================================================
  let currentThemeSetting = localStorage.getItem(THEME_STORAGE_KEY) || 'system';

  function getSystemTheme() {
    return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }

  function applyTheme(setting, animate = true) {
    currentThemeSetting = setting;
    const effectiveTheme = setting === 'system' ? getSystemTheme() : setting;

    if (animate && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      document.documentElement.classList.add('theme-transitioning');
      setTimeout(() => {
        document.documentElement.classList.remove('theme-transitioning');
      }, 200);
    }

    document.documentElement.setAttribute('data-theme', effectiveTheme);
    document.documentElement.setAttribute('data-theme-setting', setting);

    if (setting === 'system') {
      localStorage.removeItem(THEME_STORAGE_KEY);
    } else {
      localStorage.setItem(THEME_STORAGE_KEY, setting);
    }

    updateThemeUI(setting, effectiveTheme);
  }

  function updateThemeUI(setting, effectiveTheme) {
    const labelEl = $('themeBtnLabel');
    const iconEl = $('themeBtnIcon');
    if (labelEl) {
      labelEl.textContent = setting === 'system' ? 'System' : setting === 'light' ? 'Light' : 'Dark';
    }
    if (iconEl) {
      iconEl.innerHTML = setting === 'system' ? SVG_ICONS.monitor : setting === 'light' ? SVG_ICONS.sun : SVG_ICONS.moon;
    }

    document.querySelectorAll('.theme-option-item').forEach(btn => {
      const val = btn.dataset.themeValue;
      const isSelected = val === setting;
      btn.classList.toggle('selected', isSelected);
      btn.setAttribute('aria-selected', String(isSelected));
    });
  }

  function initThemeSystem() {
    applyTheme(currentThemeSetting, false);

    if (window.matchMedia) {
      window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
        if (currentThemeSetting === 'system') {
          applyTheme('system', true);
        }
      });
    }

    const toggleBtn = $('themeToggleBtn');
    const popoverMenu = $('themePopoverMenu');

    if (toggleBtn && popoverMenu) {
      toggleBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        const isOpen = popoverMenu.classList.contains('is-open');
        closeAllDropdowns('theme');
        if (!isOpen) {
          popoverMenu.classList.add('is-open');
          toggleBtn.classList.add('is-open');
          toggleBtn.setAttribute('aria-expanded', 'true');
        } else {
          closeThemePopover();
        }
      });

      popoverMenu.querySelectorAll('.theme-option-item').forEach(btn => {
        btn.addEventListener('click', (e) => {
          e.stopPropagation();
          const targetTheme = btn.dataset.themeValue;
          applyTheme(targetTheme, true);
          closeThemePopover();
          showToast(`Appearance set to ${targetTheme === 'system' ? 'System Default' : targetTheme.toUpperCase()}`, 'info', 2000);
        });
      });
    }
  }

  function closeThemePopover() {
    const popoverMenu = $('themePopoverMenu');
    const toggleBtn = $('themeToggleBtn');
    if (popoverMenu) popoverMenu.classList.remove('is-open');
    if (toggleBtn) {
      toggleBtn.classList.remove('is-open');
      toggleBtn.setAttribute('aria-expanded', 'false');
    }
  }

  // =========================================================================
  // 3. Reusable Accessible Custom Dropdown Component
  // =========================================================================
  function closeAllDropdowns(exceptInstance) {
    for (let i = activeDropdownInstances.length - 1; i >= 0; i--) {
      const inst = activeDropdownInstances[i];
      if (!inst.container || !document.body.contains(inst.container)) {
        activeDropdownInstances.splice(i, 1);
        continue;
      }
      if (inst !== exceptInstance && inst.isOpen) {
        inst.close();
      }
    }
    if (exceptInstance !== 'theme') {
      closeThemePopover();
    }
  }

  document.addEventListener('click', (e) => {
    if (!e.target.closest('.custom-dropdown-wrap') && !e.target.closest('.location-workmode-menu') && !e.target.closest('.theme-dropdown-wrap')) {
      closeAllDropdowns();
    }
  });

  class CustomDropdown {
    constructor({ container, id, ariaLabel, options, value, onChange, align = 'left', minWidth, multiple = false, searchable = false }) {
      this.container = typeof container === 'string' ? document.getElementById(container) : container;
      this.id = id;
      this.ariaLabel = ariaLabel;
      this.options = options || [];
      this.multiple = multiple;
      this.searchable = searchable;
      this.searchQuery = '';
      this.values = multiple && Array.isArray(value) ? [...value] : [];
      this.value = value !== undefined ? String(value) : (this.options[0]?.value ?? '');
      this.onChange = onChange;
      this.align = align;
      this.minWidth = minWidth;
      this.isOpen = false;
      this.focusedIndex = -1;

      this.render();
      this.bindEvents();
      activeDropdownInstances.push(this);
    }

    render() {
      if (!this.container) return;
      const selectedOpt = this.options.find(o => String(o.value) === String(this.value)) || this.options[0] || { label: '', value: '' };

      const displayLabel = this.multiple ? (this.values.length ? this.values.join(', ') : 'All role categories') : (selectedOpt.label || selectedOpt.value);
      const optionsMarkup = this.options.map((opt, idx) => {
        const isSelected = this.multiple ? this.values.includes(String(opt.value)) : String(opt.value) === String(this.value);
        return `
          <div class="custom-dropdown-option ${isSelected ? 'selected' : ''}" data-value="${esc(opt.value)}" data-index="${idx}" role="option" aria-selected="${isSelected}" tabindex="-1">
            <span class="option-label">${esc(opt.label || opt.value)}</span>
            <span class="option-check" aria-hidden="true">
              <svg class="icon icon-sm" viewBox="0 0 24 24"><polyline points="20 6 9 17 4 12"></polyline></svg>
            </span>
          </div>
        `;
      }).join('');
      this.container.innerHTML = `
        <div class="custom-dropdown-wrap" id="wrap_${this.id}">
          <button type="button" class="custom-dropdown-trigger" id="trigger_${this.id}" aria-haspopup="listbox" aria-expanded="false" aria-label="${esc(this.ariaLabel)}">
            <span class="custom-dropdown-label">${esc(displayLabel)}</span>
            <svg class="icon icon-sm chevron-icon" viewBox="0 0 24 24"><polyline points="6 9 12 15 18 9"></polyline></svg>
          </button>
          <div class="custom-dropdown-menu ${this.align === 'right' ? 'align-right' : ''} ${this.searchable ? 'is-searchable' : ''}" id="menu_${this.id}" role="${this.searchable ? 'group' : 'listbox'}" ${this.multiple && !this.searchable ? 'aria-multiselectable="true"' : ''} aria-label="${esc(this.ariaLabel)}" tabindex="-1">
            ${this.searchable ? `<input type="search" class="custom-dropdown-search" id="search_${this.id}" value="${esc(this.searchQuery)}" placeholder="Search role categories" aria-label="Search role categories" autocomplete="off" dir="ltr" spellcheck="false">` : ''}
            ${this.searchable ? `<div class="custom-dropdown-options" id="options_${this.id}" role="listbox" aria-label="${esc(this.ariaLabel)}" ${this.multiple ? 'aria-multiselectable="true"' : ''}>${optionsMarkup}</div><div class="custom-dropdown-empty" id="empty_${this.id}" role="status" hidden>No role categories found.</div>` : optionsMarkup}
          </div>
        </div>
      `;

      this.wrapEl = this.container.querySelector('.custom-dropdown-wrap');
      this.triggerEl = this.container.querySelector('.custom-dropdown-trigger');
      this.menuEl = this.container.querySelector('.custom-dropdown-menu');
      this.optionEls = Array.from(this.container.querySelectorAll('.custom-dropdown-option'));
      this.visibleOptionEls = this.optionEls;
      this.searchInput = this.container.querySelector('.custom-dropdown-search');
      this.emptyMessageEl = this.container.querySelector('.custom-dropdown-empty');

      if (this.searchable) this.filterOptions();

      if (this.minWidth) {
        this.menuEl.style.minWidth = this.minWidth;
      }
    }

    bindEvents() {
      if (!this.triggerEl) return;

      this.triggerEl.addEventListener('click', (e) => {
        e.stopPropagation();
        this.toggle();
      });

      this.triggerEl.addEventListener('keydown', (e) => {
        if (e.key === 'ArrowDown' || e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          this.open();
          this.focusFirstOrSelected();
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          this.open();
          this.focusLastOrSelected();
        }
      });

      this.menuEl.addEventListener('click', (e) => {
        const optEl = e.target.closest('.custom-dropdown-option');
        if (optEl) {
          e.stopPropagation();
          this.selectValue(optEl.dataset.value);
        }
      });

      this.searchInput?.addEventListener('input', () => {
        this.searchQuery = this.searchInput.value;
        this.filterOptions();
        this.focusedIndex = -1;
      });

      this.menuEl.addEventListener('keydown', (e) => {
        if (e.target === this.searchInput && e.key === ' ') return;
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          if (e.target === this.searchInput && this.focusedIndex < 0) this.focusFirstOrSelected();
          else this.focusNext();
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          if (e.target === this.searchInput && this.focusedIndex < 0) this.focusLastOrSelected();
          else this.focusPrev();
        } else if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          if (e.target === this.searchInput && this.focusedIndex < 0) this.focusFirstOrSelected();
          const focusedOption = this.visibleOptionEls[this.focusedIndex];
          if (focusedOption) this.selectValue(focusedOption.dataset.value);
        } else if (e.key === 'Escape' || e.key === 'Tab') {
          this.close();
          this.triggerEl.focus();
        }
      });
    }

    open() {
      closeAllDropdowns(this);
      this.isOpen = true;
      this.triggerEl.classList.add('is-open');
      this.triggerEl.setAttribute('aria-expanded', 'true');
      this.menuEl.classList.add('is-open');

      const rect = this.menuEl.getBoundingClientRect();
      if (rect.bottom > window.innerHeight - 10) {
        this.menuEl.classList.add('open-upward');
      } else {
        this.menuEl.classList.remove('open-upward');
      }
      if (rect.right > window.innerWidth - 10) {
        this.menuEl.classList.add('align-right');
      }
      if (this.searchInput) this.searchInput.focus();
    }

    close() {
      this.isOpen = false;
      this.triggerEl.classList.remove('is-open');
      this.triggerEl.setAttribute('aria-expanded', 'false');
      this.menuEl.classList.remove('is-open');
      this.focusedIndex = -1;
      if (this.searchInput && this.searchQuery) {
        this.searchQuery = '';
        this.searchInput.value = '';
        this.filterOptions();
      }
    }

    toggle() {
      if (this.isOpen) this.close();
      else this.open();
    }

    selectValue(val) {
      if (this.multiple) {
        const value = String(val);
        this.values = this.values.includes(value) ? this.values.filter(item => item !== value) : [...this.values, value];
        this.updateSelectedUI();
        if (typeof this.onChange === 'function') this.onChange([...this.values]);
        return;
      }
      const prev = this.value;
      this.value = String(val);
      this.updateSelectedUI();
      this.close();
      this.triggerEl.focus();
      if (prev !== this.value && typeof this.onChange === 'function') {
        this.onChange(this.value);
      }
    }

    setValue(val, triggerCallback = false) {
      if (this.multiple) {
        this.values = Array.isArray(val) ? [...val] : [];
        this.updateSelectedUI();
        if (triggerCallback && typeof this.onChange === 'function') this.onChange([...this.values]);
        return;
      }
      this.value = String(val);
      this.updateSelectedUI();
      if (triggerCallback && typeof this.onChange === 'function') {
        this.onChange(this.value);
      }
    }

    getValue() {
      return this.value;
    }

    filterOptions() {
      if (!this.searchable) return;
      const query = this.searchQuery.trim().toLocaleLowerCase();
      this.visibleOptionEls = this.optionEls.filter(option => {
        const matches = option.querySelector('.option-label').textContent.toLocaleLowerCase().includes(query);
        option.style.display = matches ? '' : 'none';
        return matches;
      });
      if (this.emptyMessageEl) this.emptyMessageEl.hidden = this.visibleOptionEls.length > 0;
      if (this.focusedIndex >= this.visibleOptionEls.length) this.focusedIndex = -1;
    }

    setOptions(options, selectedValue) {
      const newOpts = options || [];
      if (this.multiple) {
        this.options = newOpts;
        this.values = Array.isArray(selectedValue) ? [...selectedValue] : this.values.filter(value => newOpts.some(option => String(option.value) === value));
        const wasOpen = this.isOpen;
        this.render();
        this.bindEvents();
        if (wasOpen) this.open();
        return;
      }
      const isSame = this.options.length === newOpts.length &&
        this.options.every((opt, i) => String(opt.value) === String(newOpts[i]?.value) && String(opt.label) === String(newOpts[i]?.label));

      const newTargetValue = selectedValue !== undefined ? String(selectedValue) : this.value;
      if (isSame && this.value === newTargetValue) {
        return;
      }

      this.options = newOpts;
      if (selectedValue !== undefined) {
        this.value = String(selectedValue);
      } else if (!this.options.some(o => String(o.value) === String(this.value))) {
        this.value = this.options[0]?.value ?? '';
      }
      const wasOpen = this.isOpen;
      this.render();
      this.bindEvents();
      if (wasOpen) {
        this.open();
      }
    }

    updateSelectedUI() {
      const selectedOpt = this.options.find(o => String(o.value) === String(this.value)) || this.options[0] || { label: '', value: '' };
      const labelEl = this.container.querySelector('.custom-dropdown-label');
      if (labelEl) {
        labelEl.textContent = this.multiple ? (this.values.length ? this.values.join(', ') : 'All role categories') : (selectedOpt.label || selectedOpt.value);
      }
      this.optionEls.forEach(el => {
        const isSel = this.multiple ? this.values.includes(String(el.dataset.value)) : String(el.dataset.value) === String(this.value);
        el.classList.toggle('selected', isSel);
        el.setAttribute('aria-selected', String(isSel));
      });
    }

    focusFirstOrSelected() {
      const selIdx = this.visibleOptionEls.findIndex(el => this.multiple ? this.values.includes(String(el.dataset.value)) : String(el.dataset.value) === String(this.value));
      this.focusedIndex = selIdx >= 0 ? selIdx : (this.visibleOptionEls.length ? 0 : -1);
      this.focusIndex(this.focusedIndex);
    }

    focusLastOrSelected() {
      const selIdx = this.visibleOptionEls.findIndex(el => this.multiple ? this.values.includes(String(el.dataset.value)) : String(el.dataset.value) === String(this.value));
      this.focusedIndex = selIdx >= 0 ? selIdx : this.visibleOptionEls.length - 1;
      this.focusIndex(this.focusedIndex);
    }

    focusNext() {
      if (this.visibleOptionEls.length === 0) return;
      this.focusedIndex = (this.focusedIndex + 1) % this.visibleOptionEls.length;
      this.focusIndex(this.focusedIndex);
    }

    focusPrev() {
      if (this.visibleOptionEls.length === 0) return;
      this.focusedIndex = (this.focusedIndex - 1 + this.visibleOptionEls.length) % this.visibleOptionEls.length;
      this.focusIndex(this.focusedIndex);
    }

    focusIndex(idx) {
      this.visibleOptionEls[idx]?.focus();
    }
  }

  class LocationWorkModeDropdown {
    constructor({ container, id, ariaLabel, onChange, onOpen }) {
      this.container = typeof container === 'string' ? document.getElementById(container) : container;
      this.id = id;
      this.ariaLabel = ariaLabel;
      this.locations = [];
      this.defaultLocations = [];
      this.selectedLocations = [];
      this.selectedModes = [];
      this.locationQuery = '';
      this.isLoading = true;
      this.loadError = false;
      this.workModes = [
        { value: 'remote', label: 'Remote' },
        { value: 'hybrid', label: 'Hybrid' },
        { value: 'onsite', label: 'On-site' },
      ];
      this.onChange = onChange;
      this.onOpen = onOpen;
      this.isOpen = false;
      this.viewportScrollHandler = event => {
        if (!(event.target instanceof Node) || !this.menuEl?.contains(event.target)) this.positionMenu();
      };
      this.viewportResizeHandler = () => this.positionMenu();
      this.render();
      activeDropdownInstances.push(this);
    }

    render() {
      if (!this.container) return;
      const wasOpen = this.isOpen;
      const searchFocused = document.activeElement === this.searchEl;
      const query = this.locationQuery.trim().toLocaleLowerCase();
      const matchingLocations = this.matchingLocations(query);
      const visibleLocations = matchingLocations.slice(0, 100);
      const selectionLabel = this.selectedLocations.length || this.selectedModes.length
        ? `${this.selectedLocations.length ? `${this.selectedLocations.length} location${this.selectedLocations.length === 1 ? '' : 's'}` : 'All locations'}${this.selectedModes.length ? ` · ${this.selectedModes.map(mode => this.workModes.find(item => item.value === mode)?.label || mode).join(', ')}` : ''}`
        : 'All Locations';
      this.container.innerHTML = `
        <div class="custom-dropdown-wrap location-workmode-dropdown" id="wrap_${this.id}">
          <button type="button" class="custom-dropdown-trigger" id="trigger_${this.id}" aria-haspopup="listbox" aria-expanded="false" aria-label="${esc(this.ariaLabel)}">
            <span class="custom-dropdown-label">${esc(selectionLabel)}</span>
            <svg class="icon icon-sm chevron-icon" viewBox="0 0 24 24"><polyline points="6 9 12 15 18 9"></polyline></svg>
          </button>
          <div class="custom-dropdown-menu location-workmode-menu" id="menu_${this.id}" role="group" aria-label="${esc(this.ariaLabel)}" tabindex="-1">
            <input type="search" class="custom-dropdown-search location-workmode-search" dir="ltr" autocomplete="new-password" autocapitalize="off" spellcheck="false" placeholder="Search locations" aria-label="Search locations" value="${esc(this.locationQuery)}">
            <div class="location-workmode-columns" role="listbox" aria-label="Locations and work mode" aria-multiselectable="true">
              <section class="location-workmode-column" role="group" aria-label="Locations">
                <div class="location-workmode-heading">Locations</div>
                ${visibleLocations.length ? visibleLocations.map(value => this.optionMarkup('location', value, value)).join('') : `<span class="location-workmode-empty">${this.isLoading ? (query ? 'Searching locations…' : 'Loading locations…') : this.loadError ? 'Could not load locations. Reopen to retry.' : query ? 'No matching locations' : 'No locations available'}</span>`}
                ${matchingLocations.length > visibleLocations.length ? '<span class="location-workmode-empty">Search to find more locations</span>' : ''}
              </section>
              <section class="location-workmode-column location-workmode-mode-column" role="group" aria-label="Work mode">
                <div class="location-workmode-heading">Work mode</div>
                ${this.workModes.map(item => this.optionMarkup('mode', item.value, item.label)).join('')}
              </section>
            </div>
          </div>
        </div>
      `;
      this.wrapEl = this.container.querySelector('.custom-dropdown-wrap');
      this.triggerEl = this.container.querySelector('.custom-dropdown-trigger');
      this.menuEl = this.container.querySelector('.custom-dropdown-menu');
      this.searchEl = this.container.querySelector('.location-workmode-search');
      this.locationColumnEl = this.container.querySelector('.location-workmode-column:not(.location-workmode-mode-column)');
      this.modeColumnEl = this.container.querySelector('.location-workmode-mode-column');
      this.bindEvents();
      if (wasOpen) this.open();
      if (searchFocused) this.searchEl?.focus();
    }

    optionMarkup(kind, value, label) {
      const selected = kind === 'location'
        ? this.selectedLocations.includes(value)
        : this.selectedModes.includes(value);
      return `<button type="button" class="custom-dropdown-option location-workmode-option ${selected ? 'selected' : ''}" data-filter-kind="${kind}" data-filter-value="${esc(value)}" role="option" aria-selected="${selected}">
        <span class="option-label">${esc(label)}</span><span class="option-check" aria-hidden="true"><svg class="icon icon-sm" viewBox="0 0 24 24"><polyline points="20 6 9 17 4 12"></polyline></svg></span>
      </button>`;
    }

    renderOptionColumns() {
      if (!this.locationColumnEl || !this.modeColumnEl) return;
      const query = this.locationQuery.trim().toLocaleLowerCase();
      const matchingLocations = this.matchingLocations(query);
      const visibleLocations = matchingLocations.slice(0, 100);
      this.locationColumnEl.innerHTML = `
        <div class="location-workmode-heading">Locations</div>
        ${visibleLocations.length ? visibleLocations.map(value => this.optionMarkup('location', value, value)).join('') : `<span class="location-workmode-empty">${this.isLoading ? (query ? 'Searching locations…' : 'Loading locations…') : this.loadError ? 'Could not load locations. Reopen to retry.' : query ? 'No matching locations' : 'No locations available'}</span>`}
        ${matchingLocations.length > visibleLocations.length ? '<span class="location-workmode-empty">Search to find more locations</span>' : ''}
      `;
      this.modeColumnEl.innerHTML = `
        <div class="location-workmode-heading">Work mode</div>
        ${this.workModes.map(item => this.optionMarkup('mode', item.value, item.label)).join('')}
      `;
    }

    matchingLocations(query) {
      if (!query) return this.defaultLocations;
      const normalize = value => String(value).normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLocaleLowerCase();
      const normalizedQuery = normalize(query);
      const countryMatches = this.defaultLocations
        .filter(value => normalize(value).includes(normalizedQuery))
        .sort((a, b) => {
          const rank = value => normalize(value) === normalizedQuery ? 0 : normalize(value).startsWith(normalizedQuery) ? 1 : 2;
          return rank(a) - rank(b) || a.localeCompare(b);
        });
      const placeMatches = this.locations.filter(value => normalize(value).includes(normalizedQuery));
      return [...new Set([...countryMatches, ...placeMatches])];
    }

    updateTriggerLabel() {
      const label = this.triggerEl?.querySelector('.custom-dropdown-label');
      if (label) label.textContent = this.selectionLabel();
    }

    selectionLabel() {
      return this.selectedLocations.length || this.selectedModes.length
        ? `${this.selectedLocations.length ? `${this.selectedLocations.length} location${this.selectedLocations.length === 1 ? '' : 's'}` : 'All locations'}${this.selectedModes.length ? ` · ${this.selectedModes.map(mode => this.workModes.find(item => item.value === mode)?.label || mode).join(', ')}` : ''}`
        : 'All Locations';
    }

    bindEvents() {
      this.triggerEl?.addEventListener('click', event => {
        event.stopPropagation();
        this.toggle();
      });
      this.menuEl?.addEventListener('click', event => {
        const option = event.target.closest('.location-workmode-option');
        if (!option) return;
        event.stopPropagation();
        const kind = option.dataset.filterKind;
        const value = option.dataset.filterValue;
        const target = kind === 'location' ? this.selectedLocations : this.selectedModes;
        const index = target.indexOf(value);
        if (index >= 0) target.splice(index, 1);
        else target.push(value);
        this.updateTriggerLabel();
        this.renderOptionColumns();
        this.onChange?.(this.selectedLocations.slice(), this.selectedModes.slice());
      });
      this.searchEl?.addEventListener('input', event => {
        this.locationQuery = event.target.value;
        this.renderOptionColumns();
      });
    }

    open() {
      const wasClosed = !this.isOpen;
      closeAllDropdowns(this);
      this.isOpen = true;
      this.triggerEl?.classList.add('is-open');
      this.triggerEl?.setAttribute('aria-expanded', 'true');
      if (this.menuEl && this.menuEl.parentElement !== document.body) document.body.appendChild(this.menuEl);
      this.menuEl?.classList.add('is-open');
      this.positionMenu();
      window.addEventListener('scroll', this.viewportScrollHandler, true);
      window.addEventListener('resize', this.viewportResizeHandler);
      window.visualViewport?.addEventListener('scroll', this.viewportScrollHandler);
      window.visualViewport?.addEventListener('resize', this.viewportResizeHandler);
      if (wasClosed) {
        this.onOpen?.();
        this.searchEl?.focus();
      }
    }

    positionMenu() {
      if (!this.isOpen || !this.menuEl || !this.triggerEl) return;
      const visualViewport = window.visualViewport;
      const layoutWidth = document.documentElement.clientWidth || window.innerWidth;
      const layoutHeight = document.documentElement.clientHeight || window.innerHeight;
      const viewportLeft = visualViewport?.offsetLeft || 0;
      const viewportTop = visualViewport?.offsetTop || 0;
      const viewportRight = Math.min(layoutWidth, viewportLeft + (visualViewport?.width || layoutWidth));
      const viewportBottom = Math.min(layoutHeight, viewportTop + (visualViewport?.height || layoutHeight));
      const viewportWidth = Math.max(0, viewportRight - viewportLeft);
      const viewportHeight = Math.max(0, viewportBottom - viewportTop);
      const gutter = Math.min(40, Math.max(16, viewportWidth * 0.03));
      const width = Math.max(0, Math.min(560, viewportWidth - gutter * 2));
      const height = Math.max(0, Math.min(320, viewportHeight - gutter * 2));
      const triggerRect = this.triggerEl.getBoundingClientRect();
      this.menuEl.style.position = 'fixed';
      this.menuEl.style.minWidth = '0px';
      this.menuEl.style.width = `${width}px`;
      this.menuEl.style.maxWidth = `${width}px`;
      this.menuEl.style.height = `${height}px`;
      this.menuEl.style.maxHeight = `${height}px`;
      this.menuEl.style.setProperty('--location-menu-list-height', `${Math.min(250, Math.max(0, height - 64))}px`);
      this.menuEl.style.left = '0px';
      this.menuEl.style.right = 'auto';
      this.menuEl.style.top = '0px';
      this.menuEl.style.bottom = 'auto';
      const menuRect = this.menuEl.getBoundingClientRect();
      const menuWidth = Math.min(width, menuRect.width || width);
      const menuHeight = menuRect.height;
      const left = Math.max(viewportLeft + gutter, Math.min(triggerRect.right - menuWidth, viewportRight - menuWidth - gutter));
      const roomBelow = viewportBottom - triggerRect.bottom - 8;
      const roomAbove = triggerRect.top - viewportTop - 8;
      const openUpward = roomBelow < Math.min(menuHeight, 200) && roomAbove > roomBelow;
      const top = openUpward
        ? Math.max(viewportTop + gutter, triggerRect.top - menuHeight - 4)
        : Math.min(viewportBottom - menuHeight - gutter, triggerRect.bottom + 4);
      this.menuEl.style.left = `${left}px`;
      this.menuEl.style.top = `${top}px`;
      this.menuEl.classList.toggle('open-upward', openUpward);
    }

    close() {
      this.isOpen = false;
      this.triggerEl?.classList.remove('is-open');
      this.triggerEl?.setAttribute('aria-expanded', 'false');
      this.menuEl?.classList.remove('is-open', 'open-upward');
      window.removeEventListener('scroll', this.viewportScrollHandler, true);
      window.removeEventListener('resize', this.viewportResizeHandler);
      window.visualViewport?.removeEventListener('scroll', this.viewportScrollHandler);
      window.visualViewport?.removeEventListener('resize', this.viewportResizeHandler);
      if (this.menuEl && this.wrapEl && this.menuEl.parentElement === document.body) this.wrapEl.appendChild(this.menuEl);
      this.menuEl?.removeAttribute('style');
    }

    toggle() {
      if (this.isOpen) this.close();
      else this.open();
    }

    setLocations(values) {
      this.isLoading = false;
      this.loadError = false;
      this.locations = [...new Set(values || [])].sort((a, b) => a.localeCompare(b));
      this.defaultLocations = this.locations.filter(value => !value.includes(','));
      this.renderOptionColumns();
    }

    setLocationCatalog(values, countries) {
      this.isLoading = false;
      this.loadError = false;
      this.locations = [...new Set(values || [])].sort((a, b) => a.localeCompare(b));
      this.defaultLocations = [...new Set(countries || [])].sort((a, b) => a.localeCompare(b));
      this.renderOptionColumns();
    }

    setLoading(value) {
      this.isLoading = Boolean(value);
      if (this.isLoading) {
        this.loadError = false;
      }
      this.renderOptionColumns();
    }

    setLoadError() {
      this.isLoading = false;
      this.loadError = true;
      this.renderOptionColumns();
    }

    setValues(locations, modes) {
      this.selectedLocations = [...new Set(locations || [])];
      this.selectedModes = [...new Set(modes || [])].filter(value => this.workModes.some(item => item.value === value));
      this.updateTriggerLabel();
      this.renderOptionColumns();
    }
  }

  // =========================================================================
  // 4. Data Normalization & Formatting Helpers
  // =========================================================================
  function normalizeJob(raw) {
    if (!raw) return null;
    const score = Number(raw.match_score ?? raw.score ?? 0);
    const reasons = Array.isArray(raw.match_reasons)
      ? raw.match_reasons
      : Array.isArray(raw.reasons)
        ? raw.reasons
        : [];

    let minExp = raw.experience_min_years ?? raw.experience?.min ?? null;
    let maxExp = raw.experience_max_years ?? raw.experience?.max ?? null;
    let expLabel = raw.experience?.label || (
      minExp !== null || maxExp !== null
        ? (minExp !== null && maxExp !== null ? `${minExp}–${maxExp} yrs` : minExp !== null ? `${minExp}+ yrs` : `Up to ${maxExp} yrs`)
        : 'Not specified'
    );

    const workplace = { remote: 'Remote', hybrid: 'Hybrid', on_site: 'On-site' }[raw.source_details?.workplace_type];
    let workMode = raw.work_mode || workplace || (
      raw.location?.toLowerCase().includes('remote')
        ? 'Remote'
        : raw.location?.toLowerCase().includes('hybrid')
          ? 'Hybrid'
          : 'Not specified'
    );

    let skillsDetected = Array.isArray(raw.skills_detected)
      ? raw.skills_detected
      : reasons.filter(r => !r.includes('fit') && !r.includes('location') && !r.includes('experience') && !r.includes('stated') && !r.includes('target'));

    return {
      id: String(raw.id),
      source: raw.source || 'direct',
      source_job_id: raw.source_job_id || raw.id,
      company: raw.company || 'Unknown Company',
      title: raw.title || 'Untitled Role',
      role_category: raw.role_category || '',
      role_categories: Array.isArray(raw.role_categories) ? raw.role_categories.filter(Boolean) : (raw.role_category ? [raw.role_category] : []),
      location: (raw.location || raw.jd_location || '').split(',')
        .map(part => part.trim()).filter(Boolean).join(', ') || 'Location not specified',
      url: raw.url || '#',
      description: raw.description || '',
      description_format: raw.description_format === 'markdown' ? 'markdown' : 'plain',
      source_details: raw.source_details && typeof raw.source_details === 'object'
        ? raw.source_details
        : {},
      source_posted_at: raw.source_posted_at || raw.posted || null,
      posted_precision: raw.posted_precision || null,
      discovered_at: raw.discovered_at || null,
      discovery_latency_seconds: raw.discovery_latency_seconds ?? null,
      match_score: score,
      likely_match: Boolean(raw.likely_match),
      background_relevant: Boolean(raw.background_relevant),
      relevance_reasons: Array.isArray(raw.relevance_reasons) ? raw.relevance_reasons : [],
      match_reasons: reasons,
      alertable: Boolean(raw.alertable),
      alertability_reasons: Array.isArray(raw.alertability_reasons) ? raw.alertability_reasons : [],
      notification_status: String(raw.notification_status || 'not_eligible').toLowerCase(),
      notification_decision_reasons: Array.isArray(raw.notification_decision_reasons) ? raw.notification_decision_reasons : [],
      notification_sent_at: raw.notification_sent_at || null,
      notification_last_error: raw.notification_last_error || null,
      notification_candidate_job_id: raw.notification_candidate_job_id ?? null,
      experience_min_years: minExp,
      experience_max_years: maxExp,
      experience_provenance: raw.experience_provenance || 'unknown',
      experience_confidence: raw.experience_confidence || 'unknown',
      experience_label: expLabel,
      work_mode: workMode,
      skills_detected: skillsDetected,
      canonical_opportunity_id: raw.canonical_opportunity_id || null,
      canonical_match_method: raw.canonical_match_method || null,
      canonical_match_confidence: raw.canonical_match_confidence ?? null,
    };
  }

  function displayJobSource(job) {
    const source = String(job?.source || '').trim().toLowerCase();
    const details = job?.source_details || {};
    const board = String(details.job_board || '').trim().toLowerCase();
    const boardLabels = {
      linkedin: 'LinkedIn', naukri: 'Naukri', indeed: 'Indeed', instahyre: 'Instahyre',
      hiringcafe: 'HiringCafe', interndoor: 'InternDoor', wellfound: 'Wellfound', arc: 'Arc',
      flexjobs: 'FlexJobs', weworkremotely: 'We Work Remotely', remoteok: 'Remote OK',
      jobicy: 'Jobicy', himalayas: 'Himalayas', cutshort: 'Cutshort', hirist: 'Hirist',
      foundit: 'Foundit', peerlist: 'Peerlist', welcometothejungle: 'Welcome to the Jungle',
      jobspresso: 'Jobspresso', 'remote.co': 'Remote.co', justremote: 'JustRemote',
      virtualvocations: 'Virtual Vocations', skipthedrive: 'SkipTheDrive', pangian: 'Pangian',
      workingnomads: 'Working Nomads', remotive: 'Remotive', powertofly: 'PowerToFly',
      dribbble: 'Dribbble', landingjobs: 'Landing.jobs', careervault: 'CareerVault',
      authenticjobs: 'Authentic Jobs', upwork: 'Upwork',
    };
    if (boardLabels[board]) return boardLabels[board];
    const provider = String(details.job_board || details.provider || '').trim().toLowerCase();
    const linkedInSources = new Set([
      'linkedin',
      'brightdata_linkedin',
      'hirebase_linkedin',
      'theirstack_linkedin',
      'theirstack_api_linkedin',
    ]);
    if (linkedInSources.has(source) || (['hirebase', 'theirstack', 'theirstack_api'].includes(source) && provider === 'linkedin')) {
      return 'LinkedIn';
    }
    if (source === 'theirstack_api' && !board) return 'LinkedIn';
    const publicSourceLabels = {
      remoteok: 'Remote OK',
      himalayas: 'Himalayas',
      weworkremotely: 'We Work Remotely',
      jobicy: 'Jobicy',
    };
    if (publicSourceLabels[source]) return publicSourceLabels[source];
    return String(job?.source || 'Direct').replace(/_/g, ' ');
  }

  function jobTimestamp(job) {
    return job.source_posted_at || job.discovered_at || null;
  }

  function ageHours(timestamp) {
    if (!timestamp) return 9999;
    const diff = Date.now() - new Date(timestamp).getTime();
    return Math.max(0, diff / 3600000);
  }

  function staleJobNotice(job) {
    const details = job?.source_details && typeof job.source_details === 'object'
      ? job.source_details
      : {};
    const status = [details.status, details.listing_status, details.job_status, details.state]
      .filter(Boolean).join(' ').toLowerCase();
    if (/closed|expired|filled|removed|no longer accepting/.test(status)) {
      return 'The source reports that this posting may be closed or expired. Verify before applying.';
    }

    const expiryValue = details.expires_at || details.expiry_date || details.expiration_date || details.expires;
    const expiryTime = expiryValue ? new Date(expiryValue).getTime() : NaN;
    if (Number.isFinite(expiryTime) && expiryTime <= Date.now()) {
      return 'The listed expiry date has passed. Verify the posting before applying.';
    }

    const postedAt = jobTimestamp(job);
    if (postedAt && ageHours(postedAt) >= 24 * 30) {
      return 'This posting is over 30 days old and may have closed or expired. Verify before applying.';
    }
    return '';
  }

  function fmtAge(timestamp) {
    if (!timestamp) return 'time unknown';
    const hours = ageHours(timestamp);
    if (hours < 1) {
      const mins = Math.max(1, Math.round(hours * 60));
      return `${mins}m ago`;
    }
    if (hours < 24) {
      return `${Math.round(hours)}h ago`;
    }
    const days = Math.round(hours / 24);
    return `${days}d ago`;
  }

  function fmtTimestamp(timestamp, precision) {
    if (!timestamp) return 'Not specified';
    const date = new Date(timestamp);
    if (Number.isNaN(date.getTime())) return 'Not specified';
    if (precision === 'date' || precision === 'day') {
      return date.toLocaleString('en-IN', {
        timeZone: 'Asia/Kolkata',
        day: '2-digit',
        month: 'short',
        year: 'numeric',
      }) + ' (date only)';
    }
    return date.toLocaleString('en-IN', {
      timeZone: 'Asia/Kolkata',
      day: '2-digit',
      month: 'short',
      year: 'numeric',
      hour: 'numeric',
      minute: '2-digit',
      hour12: true,
    }) + ' IST';
  }

  function getScoreTierClass(score) {
    if (score >= 90) return 'high';
    if (score >= 70) return 'strong';
    if (score >= 55) return 'mod';
    return 'norm';
  }

  function formatIntelligenceReason(rawReason) {
    if (!rawReason) return { text: '', type: 'neutral', icon: '•' };
    const str = String(rawReason).trim();
    const lower = str.toLowerCase();

    if (lower.startsWith('target location')) {
      return { text: str.replace(/^target location:?/i, 'Location match:').trim(), type: 'success', icon: '✓' };
    }
    if (lower.includes('location outside')) {
      return { text: 'Location outside target', type: 'warning', icon: '✕' };
    }
    if (lower.startsWith('target-role match')) {
      return { text: str.replace(/^target-role match:?/i, 'Role match:').trim(), type: 'success', icon: '✓' };
    }
    if (lower.includes('no configured target-role match')) {
      return { text: 'Role title outside target profile', type: 'neutral', icon: '•' };
    }
    if (lower.includes('experience compatible')) {
      return { text: str.replace(/^experience compatible:?/i, 'Exp match:').trim(), type: 'success', icon: '✓' };
    }
    if (lower.includes('exceeds candidate')) {
      return { text: str.replace(/^experience minimum/i, 'Min exp').trim(), type: 'warning', icon: '✕' };
    }
    if (lower.includes('experience not stated')) {
      return { text: 'Exp unspecified in source', type: 'neutral', icon: '•' };
    }
    if (lower.includes('title exclude') || lower.includes('role category excluded')) {
      return { text: str, type: 'warning', icon: '✕' };
    }
    if (lower.includes('not a profile match')) {
      return { text: 'Below threshold match criteria', type: 'neutral', icon: '•' };
    }
    return { text: str, type: 'skill', icon: '✓' };
  }

  // =========================================================================
  // 5. Server-Owned Applied Jobs Store
  // =========================================================================
  async function loadAppliedJobs() {
    const storageKey = legacyAppliedStorageKey();
    let legacyRecords = [];
    try {
      const raw = localStorage.getItem(storageKey);
      const parsed = raw ? JSON.parse(raw) : [];
      legacyRecords = Array.isArray(parsed) ? parsed : [];
    } catch (error) {
      console.warn('Failed to read legacy applied jobs from localStorage', error);
    }

    const response = await authClient.request('/applications');
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || `Could not load applications (HTTP ${response.status}).`);

    if (legacyRecords.length) {
      let imported = 0;
      let alreadyPresent = 0;
      let skipped = 0;
      let importFailed = false;
      for (let offset = 0; offset < legacyRecords.length; offset += 500) {
        const batch = legacyRecords.slice(offset, offset + 500);
        const importResponse = await authClient.request('/applications/import', {
          method: 'POST', body: { applications: batch },
        });
        const importData = await importResponse.json().catch(() => ({}));
        if (!importResponse.ok) {
          importFailed = true;
          console.warn('Legacy application import failed', importData.detail || importResponse.status);
          break;
        }
        imported += Number(importData.imported || 0);
        alreadyPresent += Number(importData.already_present || 0);
        skipped += Number(importData.skipped || 0);
      }
      if (!importFailed && skipped === 0) {
        localStorage.removeItem(storageKey);
      }
      if (imported) showToast(`Imported ${imported} application record(s) from this browser`, 'success');
      if (skipped) showToast(`${skipped} old application record(s) could not be matched to a saved job. Your local copy was kept.`, 'warning', 7000);
      if (importFailed) showToast('Older application records could not all be imported. The browser copy was kept.', 'warning', 7000);
      if (imported || alreadyPresent) {
        const refreshed = await authClient.request('/applications');
        const refreshedData = await refreshed.json().catch(() => ({}));
        if (!refreshed.ok) throw new Error(refreshedData.detail || 'Could not refresh application records after import.');
        state.appliedJobs = Array.isArray(refreshedData.applications) ? refreshedData.applications : [];
      } else {
        state.appliedJobs = Array.isArray(data.applications) ? data.applications : [];
      }
    } else {
      state.appliedJobs = Array.isArray(data.applications) ? data.applications : [];
    }
    updateAppliedCountBadge();
  }

  function isJobApplied(jobId) {
    return state.appliedJobs.some(item => String(item.job_id ?? item.id) === String(jobId));
  }

  async function toggleMarkJobApplied(job) {
    try {
      await appliedJobsReady;
      const existing = state.appliedJobs.find(item => String(item.job_id ?? item.id) === String(job.id));
      const url = existing ? `/applications/${encodeURIComponent(existing.id)}` : '/applications';
      const response = await authClient.request(url, existing
        ? { method: 'DELETE' }
        : { method: 'POST', body: { job_id: Number(job.id) } });
      const data = response.status === 204 ? {} : await response.json().catch(() => ({}));
      if (!response.ok) {
        showToast(data.detail || `Could not update application tracking (HTTP ${response.status}).`, 'error', 7000);
        return;
      }

      if (existing) {
        state.appliedJobs = state.appliedJobs.filter(item => String(item.id) !== String(existing.id));
        showToast(`Removed "${job.title}" from Applied tracking`, 'info');
      } else {
        const item = data.application;
        if (item && !state.appliedJobs.some(current => String(current.id) === String(item.id))) {
          state.appliedJobs.unshift(item);
        }
        showToast(`Marked "${job.title}" at ${job.company} as Applied`, 'success');
      }
      updateAppliedCountBadge();
      renderFeed();
      if (state.selectedJobId === String(job.id)) updateInspectorAppliedButton(job);
      if (state.activeSection === 'appliedSection') renderAppliedTable();
    } catch (error) {
      showToast(error.message || 'Application tracking is temporarily unavailable.', 'error', 7000);
    }
  }

  async function updateAppliedJobStatus(applicationId, newStatus) {
    try {
      const response = await authClient.request(`/applications/${encodeURIComponent(applicationId)}`, {
        method: 'PATCH', body: { status: newStatus },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        showToast(data.detail || 'Could not update application status.', 'error', 7000);
        return;
      }
      const index = state.appliedJobs.findIndex(item => String(item.id) === String(applicationId));
      if (index >= 0) state.appliedJobs[index] = data.application;
      renderAppliedStats();
      showToast(`Status updated to ${newStatus}`, 'info');
    } catch (error) {
      showToast(error.message || 'Could not update application status.', 'error', 7000);
    }
  }

  async function updateAppliedJobNotes(applicationId, notes) {
    try {
      const response = await authClient.request(`/applications/${encodeURIComponent(applicationId)}`, {
        method: 'PATCH', body: { notes },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) showToast(data.detail || 'Could not save application notes.', 'error', 7000);
      else {
        const index = state.appliedJobs.findIndex(item => String(item.id) === String(applicationId));
        if (index >= 0) state.appliedJobs[index] = data.application;
      }
    } catch (error) {
      showToast(error.message || 'Could not save application notes.', 'error', 7000);
    }
  }

  async function removeAppliedJob(applicationId) {
    try {
      const response = await authClient.request(`/applications/${encodeURIComponent(applicationId)}`, { method: 'DELETE' });
      const data = response.status === 204 ? {} : await response.json().catch(() => ({}));
      if (!response.ok) {
        showToast(data.detail || 'Could not remove application record.', 'error', 7000);
        return;
      }
      state.appliedJobs = state.appliedJobs.filter(item => String(item.id) !== String(applicationId));
      updateAppliedCountBadge();
      renderAppliedTable();
      renderFeed();
      showToast('Application record removed', 'info');
    } catch (error) {
      showToast(error.message || 'Could not remove application record.', 'error', 7000);
    }
  }

  function updateAppliedCountBadge() {
    const badge = $('appliedNavCount');
    if (badge) badge.textContent = state.appliedJobs.length;
  }

  // =========================================================================
  // 6. Tag Input Component Implementation
  // =========================================================================
  function initTagInput(containerId, inputId, initialTags = [], { catalogOnly = false, roleTitleHelp = false } = {}) {
    const container = $(containerId);
    const input = $(inputId);
    if (!container || !input) return null;

    let tags = [...initialTags];
    let roleTitleAnchor = null;
    let roleTitleActive = '';
    let suppressRoleTitleFocus = false;
    const roleTitleCache = new Map();
    const roleTitlePopover = roleTitleHelp ? document.createElement('section') : null;
    if (roleTitlePopover) {
      roleTitlePopover.className = 'role-title-popover';
      roleTitlePopover.setAttribute('role', 'dialog');
      roleTitlePopover.setAttribute('aria-label', 'Job title phrases for this category');
      roleTitlePopover.hidden = true;
      roleTitlePopover.style.width = 'min(360px, calc(100vw - 24px))';
      container.appendChild(roleTitlePopover);
    }

    function closeRoleTitlePopover() {
      if (!roleTitlePopover) return;
      roleTitleAnchor?.setAttribute('aria-expanded', 'false');
      roleTitlePopover.hidden = true;
      roleTitleAnchor = null;
      roleTitleActive = '';
    }

    function positionRoleTitlePopover(anchor) {
      if (!roleTitlePopover || !anchor) return;
      const anchorRect = anchor.getBoundingClientRect();
      const containerRect = container.getBoundingClientRect();
      const panelRect = roleTitlePopover.getBoundingClientRect();
      const width = Math.min(panelRect.width || 360, 360, window.innerWidth - 24);
      const left = Math.max(0, Math.min(
        anchorRect.left - containerRect.left,
        window.innerWidth - width - 12 - containerRect.left,
      ));
      let top = anchorRect.bottom - containerRect.top + 6;
      if (anchorRect.bottom + panelRect.height > window.innerHeight - 12) {
        top = anchorRect.top - containerRect.top - panelRect.height - 6;
      }
      roleTitlePopover.style.left = `${left}px`;
      roleTitlePopover.style.top = `${Math.max(0, top)}px`;
      roleTitlePopover.style.width = `${width}px`;
    }

    function renderRoleTitlePhrases(data, loading = false, error = '') {
      if (!roleTitlePopover) return;
      const titles = Array.isArray(data?.titles) ? data.titles : [];
      const examples = Array.isArray(data?.automatic_examples) ? data.automatic_examples : [];
      const suggestions = Array.isArray(data?.your_suggestions) ? data.your_suggestions : [];
      const titleRows = titles.map(title => `<li>${esc(title)}<small>Shared title phrase</small></li>`).join('');
      const exampleRows = examples.map(title => `<li>${esc(title)}<small>Recent job classified here automatically</small></li>`).join('');
      const suggestionRows = suggestions.map(item => {
        const stateText = item.status === 'pending' ? 'Active for you · awaiting admin review'
          : item.status === 'rejected' ? 'Active for you · not added globally'
            : 'Active for you · approved globally';
        return `<li>${esc(item.title)}<small>${stateText}</small></li>`;
      }).join('');
      const status = loading ? '<p class="role-title-status" role="status">Loading title phrases…</p>'
        : error ? `<p class="role-title-status" role="status">${esc(error)}</p>`
          : (!titleRows && !exampleRows ? '<p class="role-title-status">No mapped or recent title examples yet. Automatic category matching still applies.</p>' : '');
      roleTitlePopover.innerHTML = `
        <header><strong>${esc(roleTitleActive)}</strong><button type="button" data-role-title-close aria-label="Close title phrases">&times;</button></header>
        <p class="role-title-intro">Shared title phrases and recent jobs classified in this category</p>
        ${status}
        <ul class="role-title-list">${titleRows}${exampleRows}${suggestionRows}</ul>
        <form class="role-title-suggest-form">
          <label for="roleTitleSuggestInput">Missing a matching title?</label>
          <div><input id="roleTitleSuggestInput" class="number-field-input" type="text" maxlength="120" placeholder="e.g. Platform Engineer" required><button class="btn-pill btn-pill-primary" type="submit">Add title</button></div>
          <small>Your title applies to your matches right away. Admin review is only needed to share it with everyone.</small>
        </form>`;
      if (!roleTitlePopover.hidden && roleTitleAnchor) positionRoleTitlePopover(roleTitleAnchor);
    }

    async function showRoleTitlePopover(anchor) {
      if (!roleTitlePopover || !anchor) return;
      const category = anchor.dataset.roleTitle || '';
      if (!category) return;
      if (roleTitleAnchor && roleTitleAnchor !== anchor) roleTitleAnchor.setAttribute('aria-expanded', 'false');
      roleTitleAnchor = anchor;
      roleTitleActive = category;
      anchor.setAttribute('aria-expanded', 'true');
      roleTitlePopover.hidden = false;
      const cached = roleTitleCache.get(category);
      renderRoleTitlePhrases(cached || {}, !cached);
      positionRoleTitlePopover(anchor);
      if (cached) return;
      try {
        const params = new URLSearchParams({ category });
        const response = await authClient.request(`/profile-taxonomy/role-title-phrases?${params}`, { cache: 'no-store' });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.detail || 'Title phrases could not be loaded.');
        roleTitleCache.set(category, data);
        if (roleTitleActive === category && roleTitleAnchor === anchor) renderRoleTitlePhrases(data);
      } catch (error) {
        if (roleTitleActive === category && roleTitleAnchor === anchor) renderRoleTitlePhrases(null, false, error.message || 'Title phrases could not be loaded.');
      }
    }

    function renderTags() {
      closeRoleTitlePopover();
      container.querySelectorAll('.tag-chip-item').forEach(el => el.remove());
      tags.forEach((tag, idx) => {
        const chip = document.createElement('span');
        chip.className = `tag-chip-item${roleTitleHelp ? ' role-title-chip' : ''}`;
        chip.innerHTML = roleTitleHelp
          ? `<button type="button" class="role-title-trigger" data-role-title="${esc(tag)}" aria-haspopup="dialog" aria-expanded="false">${esc(tag)}</button><button type="button" class="tag-chip-remove" data-index="${idx}" aria-label="Remove ${esc(tag)}">&times;</button>`
          : `${esc(tag)} <button type="button" class="tag-chip-remove" data-index="${idx}" aria-label="Remove ${esc(tag)}">&times;</button>`;
        container.insertBefore(chip, input);
      });
      container.dispatchEvent(new CustomEvent('tag-input-change', { bubbles: true, detail: { tags: [...tags] } }));
    }

    function readRenderedTags() {
      return [...container.querySelectorAll('.tag-chip-item')]
        .map(chip => {
          const label = chip.cloneNode(true);
          const roleLabel = label.querySelector('.role-title-trigger')?.textContent || '';
          label.querySelectorAll('.tag-chip-remove, .role-title-trigger').forEach(remove => remove.remove());
          return roleLabel.trim() || label.textContent.trim();
        })
        .filter(Boolean);
    }

    function addTag(value) {
      const clean = value.trim().replace(/^,+|,+$/g, '');
      if (clean && !tags.includes(clean)) {
        if (container.dataset.preferenceLocationMode) {
          tags = clean.toLocaleLowerCase() === 'anywhere in the world'
            ? ['Anywhere in the World']
            : [...tags.filter(tag => tag.toLocaleLowerCase() !== 'anywhere in the world'), clean];
        } else {
          tags.push(clean);
        }
        renderTags();
      }
      input.value = '';
    }

    function removeTag(index) {
      tags.splice(index, 1);
      renderTags();
    }

    input.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ',') {
        if (catalogOnly) return;
        e.preventDefault();
        addTag(input.value);
      } else if (e.key === 'Backspace' && input.value === '' && tags.length > 0) {
        removeTag(tags.length - 1);
      }
    });

    input.addEventListener('blur', () => {
      if (!catalogOnly && input.value.trim()) addTag(input.value);
    });

    container.addEventListener('click', e => {
      const roleTrigger = e.target.closest('.role-title-trigger');
      if (roleTrigger) {
        e.preventDefault();
        e.stopPropagation();
        void showRoleTitlePopover(roleTrigger);
        return;
      }
      if (roleTitlePopover?.contains(e.target)) return;
      if (roleTitlePopover && e.target.closest('.tag-text-input') === input) closeRoleTitlePopover();
      const removeBtn = e.target.closest('.tag-chip-remove');
      if (removeBtn) {
        e.stopPropagation();
        removeTag(Number(removeBtn.dataset.index));
      } else {
        input.focus();
      }
    });

    if (roleTitlePopover) {
      container.addEventListener('pointerover', event => {
        const trigger = event.target.closest('.role-title-trigger');
        if (event.pointerType === 'touch' || !trigger || trigger.contains(event.relatedTarget)) return;
        void showRoleTitlePopover(trigger);
      });
      container.addEventListener('focusin', event => {
        const trigger = event.target.closest('.role-title-trigger');
        if (trigger && !suppressRoleTitleFocus) void showRoleTitlePopover(trigger);
      });
      container.addEventListener('pointerleave', closeRoleTitlePopover);
      document.addEventListener('pointerdown', event => {
        if (!container.contains(event.target)) closeRoleTitlePopover();
      });
      document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && !roleTitlePopover.hidden) {
          const anchor = roleTitleAnchor;
          closeRoleTitlePopover();
          if (anchor) {
            suppressRoleTitleFocus = true;
            anchor.focus();
            setTimeout(() => { suppressRoleTitleFocus = false; }, 0);
          }
        }
      });
      window.addEventListener('resize', closeRoleTitlePopover);
      window.addEventListener('scroll', closeRoleTitlePopover, true);
      roleTitlePopover.addEventListener('click', event => {
        if (event.target.closest('[data-role-title-close]')) closeRoleTitlePopover();
      });
      roleTitlePopover.addEventListener('submit', async event => {
        if (!event.target.matches('.role-title-suggest-form')) return;
        event.preventDefault();
        const form = event.target;
        const field = form.querySelector('input');
        const button = form.querySelector('button[type="submit"]');
        const title = field?.value.trim() || '';
        if (!title) { field?.focus(); return; }
        if (button) button.disabled = true;
        try {
          const response = await authClient.request('/profile-taxonomy/role-title-suggestions', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ category: roleTitleActive, title }),
          });
          const data = await response.json().catch(() => ({}));
          if (!response.ok) throw new Error(data.detail || 'Title suggestion could not be saved.');
          roleTitleCache.delete(roleTitleActive);
          showToast(data.suggestion?.already_global
            ? 'That title is already shared for this category.'
            : 'Title added to your matching and sent to admin for review.', data.suggestion?.already_global ? 'info' : 'success');
          if (roleTitleAnchor) await showRoleTitlePopover(roleTitleAnchor);
        } catch (error) {
          renderRoleTitlePhrases(roleTitleCache.get(roleTitleActive) || {}, false, error.message || 'Title suggestion could not be saved.');
        } finally {
          if (button?.isConnected) button.disabled = false;
        }
      });
    }

    renderTags();

    tagInputs[containerId] = {
      add: addTag,
      getTags: () => {
        // Commit any text still in the input, then prefer the chips the user
        // can actually see. This keeps a visual tag and the submitted payload
        // in sync even if the browser's blur/click ordering differs.
        if (!catalogOnly && input.value.trim()) addTag(input.value);
        const rendered = readRenderedTags();
        return rendered.length ? rendered : [...tags];
      },
      setTags: newTags => {
        tags = Array.isArray(newTags) ? [...newTags] : [];
        if (container.dataset.preferenceLocationMode && tags.some(tag => String(tag).toLocaleLowerCase() === 'anywhere in the world')) {
          tags = ['Anywhere in the World'];
        }
        renderTags();
      },
    };

    return tagInputs[containerId];
  }

  function initTaxonomyAutocomplete(inputId, kind, containerId) {
    const input = $(inputId);
    const container = $(containerId);
    if (!input || !container) return;
    const popup = document.createElement('div');
    popup.className = 'taxonomy-suggestions';
    popup.id = `${inputId}Suggestions`;
    popup.setAttribute('role', 'listbox');
    popup.hidden = true;
    container.appendChild(popup);
    const requestPanel = document.createElement('div');
    requestPanel.className = 'taxonomy-request-panel';
    requestPanel.hidden = true;
    const noun = kind === 'role' ? 'category' : kind;
    requestPanel.innerHTML = `<label>Suggest a ${noun} for admin review<input type="text" maxlength="120" data-request-value placeholder="Enter a ${noun}"></label><div><button type="button" class="btn-pill btn-pill-primary" data-request-send>Submit suggestion</button><button type="button" class="btn-pill btn-pill-secondary" data-request-cancel>Cancel</button></div><p class="form-help-text" data-request-status role="status" aria-live="polite"></p>`;
    container.appendChild(requestPanel);
    input.setAttribute('aria-autocomplete', 'list');
    input.setAttribute('aria-controls', popup.id);
    let timer = 0;
    let sequence = 0;
    let items = [];
    let active = -1;
    let loading = false;
    let errorMessage = '';

    const close = ({ hideRequest = false } = {}) => {
      sequence += 1;
      clearTimeout(timer);
      popup.hidden = true;
      items = [];
      active = -1;
      loading = false;
      errorMessage = '';
      if (hideRequest) requestPanel.hidden = true;
    };
    const choose = item => {
      const label = kind === 'location' ? (item.path || item.label) : item.label;
      tagInputs[containerId]?.add(label);
      close();
    };
    const render = () => {
      const query = input.value.trim();
      if (!items.length && !query && !loading && !errorMessage) { popup.hidden = true; return; }
      const normalizeValue = value => String(value || '').normalize('NFKC').toLocaleLowerCase().replace(/[^\p{L}\p{N}+#]+/gu, ' ').trim().replace(/\s+/g, ' ');
      const normalizedQuery = normalizeValue(query);
      const exactMatch = normalizedQuery && items.some(item => {
        const path = kind === 'location' ? String(item.path || '') : '';
        return [item.label, path, ...path.split(',')].some(value => normalizeValue(value) === normalizedQuery);
      });
      const optionsMarkup = items.map((item, index) => {
        const label = kind === 'location' ? item.path || item.label : item.label;
        const sublabel = kind === 'location' && item.path !== item.label ? item.label : '';
        return `<button type="button" class="taxonomy-suggestion${index === active ? ' is-active' : ''}" role="option" aria-selected="${index === active}" data-index="${index}"><span>${esc(label)}</span>${sublabel ? `<small>${esc(sublabel)}</small>` : ''}</button>`;
      }).join('');
      const statusMarkup = loading ? '<div class="taxonomy-suggestion-status" role="status">Searching…</div>'
        : errorMessage ? `<div class="taxonomy-suggestion-status" role="status">${esc(errorMessage)}</div>` : '';
      const otherMarkup = query && !exactMatch
        ? `<button type="button" class="taxonomy-other-action" data-taxonomy-other${loading ? ' disabled' : ''}>Other · Suggest “${esc(query)}” for admin review</button>`
        : '';
      popup.innerHTML = optionsMarkup + statusMarkup + otherMarkup;
      popup.hidden = false;
    };
    const openRequest = () => {
      popup.hidden = true;
      requestPanel.querySelector('[data-request-value]').value = input.value.trim();
      requestPanel.querySelector('[data-request-status]').textContent = '';
      requestPanel.hidden = false;
      requestPanel.querySelector('[data-request-value]').focus();
    };
    const search = query => {
      clearTimeout(timer);
      const requestId = ++sequence;
      items = [];
      active = -1;
      loading = true;
      errorMessage = '';
      render();
      timer = setTimeout(async () => {
        const params = new URLSearchParams({ kind, q: query.slice(0, 120), limit: '12' });
        try {
          if (kind === 'location' && window.JobBeeperLocationCatalog) {
            try {
              await window.JobBeeperLocationCatalog.load(authClient);
              if (requestId !== sequence) return;
              items = window.JobBeeperLocationCatalog.search(query, 12);
            } catch {
              const response = await authClient.request(`/profile-taxonomy/options?${params}`, { cache: 'no-store' });
              if (!response.ok) throw new Error('suggestions unavailable');
              const data = await response.json();
              if (requestId !== sequence) return;
              items = Array.isArray(data.items) ? data.items : [];
            }
          } else {
            const response = await authClient.request(`/profile-taxonomy/options?${params}`, { cache: 'no-store' });
            if (!response.ok) throw new Error('suggestions unavailable');
            const data = await response.json();
            if (requestId !== sequence) return;
            items = Array.isArray(data.items) ? data.items : [];
          }
          items = items.filter(item => !(kind === 'role' && String(item.label || '').trim().toLocaleLowerCase() === 'other'));
          active = -1;
          loading = false;
          render();
        } catch {
          if (requestId !== sequence) return;
          items = [];
          active = -1;
          loading = false;
          errorMessage = 'Could not load suggestions. You can still suggest a value for admin review.';
          render();
        }
      }, 220);
    };

    input.addEventListener('focus', () => search(input.value.trim()));
    input.addEventListener('input', () => search(input.value.trim()));
    input.addEventListener('keydown', event => {
      if (popup.hidden) return;
      if ((event.key === 'ArrowDown' || event.key === 'ArrowUp') && items.length) {
        event.preventDefault();
        event.stopImmediatePropagation();
        active = active < 0 ? (event.key === 'ArrowDown' ? 0 : items.length - 1)
          : (active + (event.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length;
        render();
      } else if (event.key === 'Enter' && active >= 0 && items[active]) {
        event.preventDefault();
        event.stopImmediatePropagation();
        choose(items[active]);
      } else if (event.key === 'Enter' && input.value.trim() && !loading) {
        event.preventDefault();
        event.stopImmediatePropagation();
        openRequest();
      } else if (event.key === 'Escape') {
        close();
      }
    }, true);
    popup.addEventListener('mousedown', event => event.preventDefault());
    popup.addEventListener('click', event => {
      if (event.target.closest('[data-taxonomy-other]')) { openRequest(); return; }
      const option = event.target.closest('[data-index]');
      if (option) choose(items[Number(option.dataset.index)]);
    });
    requestPanel.addEventListener('click', async event => {
      if (event.target.closest('[data-request-cancel]')) { requestPanel.hidden = true; return; }
      if (!event.target.closest('[data-request-send]')) return;
      const valueInput = requestPanel.querySelector('[data-request-value]');
      const status = requestPanel.querySelector('[data-request-status]');
      const label = valueInput.value.trim().replace(/\s+/g, ' ');
      if (!label) { valueInput.focus(); return; }
      const button = requestPanel.querySelector('[data-request-send]');
      button.disabled = true;
      status.textContent = 'Sending suggestion…';
      try {
        const response = await authClient.request('/profile-taxonomy/requests', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ kind, label }),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.detail || `Suggestion could not be sent (HTTP ${response.status}).`);
        tagInputs[containerId]?.add(label);
        input.value = '';
        requestPanel.hidden = true;
        showToast(data.request?.duplicate ? 'This suggestion is already awaiting admin review.' : 'Added to your preferences and sent to the admin for review.', 'success');
        close();
      } catch (error) {
        status.textContent = error.message || 'Suggestion could not be sent.';
      } finally {
        button.disabled = false;
      }
    });
    requestPanel.querySelector('[data-request-value]').addEventListener('keydown', event => {
      if (event.key === 'Enter') {
        event.preventDefault();
        requestPanel.querySelector('[data-request-send]').click();
      }
    });
    input.addEventListener('blur', () => setTimeout(() => {
      if (!container.contains(document.activeElement)) close({ hideRequest: true });
    }, 120));
    document.addEventListener('pointerdown', event => {
      if (!container.contains(event.target)) close({ hideRequest: true });
    }, true);
  }

  let taxonomyAdminParent = null;
  let taxonomyAdminSearchTimer = 0;
  let taxonomyAdminRequestId = 0;
  const taxonomyRequestParents = new Map();
  const taxonomyRequestSearchTimers = new Map();
  const taxonomyRequestSearchSequences = new Map();

  function renderTaxonomyRequests(requests) {
    const mount = $('taxonomyRequests');
    if (!mount) return;
    mount.innerHTML = requests.length ? requests.map(request => {
      const parent = taxonomyRequestParents.get(request.id);
      return `<article class="taxonomy-admin-row taxonomy-request-row" data-request-id="${esc(request.id)}" data-request-kind="${esc(request.kind)}">
        <div class="taxonomy-admin-item-meta"><b>${esc(request.label)}</b><small>${esc(request.kind)} · ${esc(request.email)} · ${esc(request.submitted_at)}</small></div>
        ${request.kind === 'location' ? `<div class="taxonomy-request-parent"><input class="number-field-input" data-parent-search aria-label="Search parent country or state" placeholder="Search parent country or state" value="${esc(parent?.path || '')}"><div class="taxonomy-parent-options" data-parent-options hidden></div>${parent ? `<small>Selected parent: ${esc(parent.path)} (${esc(parent.level)})</small>` : ''}</div>` : ''}
        <div class="taxonomy-admin-item-actions">
          ${request.kind === 'location' ? `<button class="btn-pill btn-pill-primary" type="button" data-review-action="approve-country">Add as country</button><button class="btn-pill btn-pill-primary" type="button" data-review-action="approve">Add under parent</button>` : `<button class="btn-pill btn-pill-primary" type="button" data-review-action="approve">Approve to catalog</button>`}
          <button class="btn-pill btn-pill-secondary" type="button" data-review-action="reject">Reject</button>
        </div>
      </article>`;
    }).join('') : '<div class="taxonomy-admin-empty">No member suggestions are waiting for review.</div>';
  }

  async function loadTaxonomyRequests() {
    if (!state.isAdmin) return;
    const status = $('taxonomyRequestsStatus');
    if (status) status.textContent = 'Loading member suggestions…';
    try {
      const response = await authClient.request('/admin/profile-taxonomy/requests?status=pending&limit=100', { cache: 'no-store' });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Suggestions could not be loaded (HTTP ${response.status}).`);
      const requests = Array.isArray(data.requests) ? data.requests : [];
      renderTaxonomyRequests(requests);
      if (status) status.textContent = `${requests.length} pending suggestion${requests.length === 1 ? '' : 's'}.`;
    } catch (error) {
      if (status) status.textContent = error.message || 'Suggestions could not be loaded.';
      renderTaxonomyRequests([]);
    }
  }

  async function searchTaxonomyRequestParents(row, query, requestSequence) {
    const results = row.querySelector('[data-parent-options]');
    const requestId = row.dataset.requestId;
    if (!query.trim() || !row.isConnected || taxonomyRequestSearchSequences.get(requestId) !== requestSequence) return;
    try {
      const params = new URLSearchParams({ kind: 'location', q: query.trim(), limit: '25' });
      const response = await authClient.request(`/admin/profile-taxonomy/items?${params}`, { cache: 'no-store' });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || 'Location catalog search failed.');
      if (!row.isConnected || taxonomyRequestSearchSequences.get(requestId) !== requestSequence
        || row.querySelector('[data-parent-search]')?.value.trim() !== query.trim()) return;
      const options = (data.items || []).filter(item => item.enabled && ['country', 'state'].includes(item.level));
      results.innerHTML = options.map(item => `<button type="button" data-parent-id="${esc(item.id)}" data-parent-level="${esc(item.level)}" data-parent-path="${esc(item.path || item.label)}">${esc(item.path || item.label)} · ${esc(item.level)}</button>`).join('') || '<span>No country or state found.</span>';
      results.hidden = false;
    } catch (error) {
      if (!row.isConnected || taxonomyRequestSearchSequences.get(requestId) !== requestSequence) return;
      results.innerHTML = `<span>${esc(error.message || 'Location search failed.')}</span>`;
      results.hidden = false;
    }
  }

  async function reviewTaxonomyRequest(row, action) {
    const requestId = row.dataset.requestId;
    const kind = row.dataset.requestKind;
    const parent = taxonomyRequestParents.get(requestId);
    if (action === 'approve' && kind === 'location' && !parent?.id) {
      showToast('Choose a parent country or state, or use Add as country.', 'error');
      return;
    }
    const buttons = [...row.querySelectorAll('button')];
    buttons.forEach(button => { button.disabled = true; });
    try {
      const payload = action.startsWith('approve')
        ? { action: 'approve', ...(action === 'approve' && kind === 'location' ? { parent_id: parent.id } : {}) }
        : { action: 'reject' };
      const response = await authClient.request(`/admin/profile-taxonomy/requests/${encodeURIComponent(requestId)}/review`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Suggestion review failed (HTTP ${response.status}).`);
      taxonomyRequestParents.delete(requestId);
      if (kind === 'location' && action.startsWith('approve')) invalidateLocationFilterCache();
      showToast(action === 'reject' ? 'Member suggestion rejected.' : 'Suggestion added to the shared catalog.', 'success');
      await Promise.all([loadTaxonomyRequests(), loadTaxonomyAdminItems(), loadRoleCategorySignals()]);
      if (kind === 'role' && action.startsWith('approve')) {
        void populateRoleCategoryFilterOptions();
        void loadRoleCategorySignals();
      }
    } catch (error) {
      showToast(error.message || 'Suggestion review failed.', 'error', 7000);
      buttons.forEach(button => { button.disabled = false; });
    }
  }

  function renderTaxonomyAdminItems(items) {
    const mount = $('taxonomyAdminItems');
    if (!mount) return;
    mount.innerHTML = items.length ? items.map(item => `
      <article class="taxonomy-admin-row" data-item-id="${esc(item.id)}">
        <div class="taxonomy-admin-item-meta">
          <input class="number-field-input taxonomy-admin-label" aria-label="Rename ${esc(item.label)}" maxlength="120" value="${esc(item.label)}">
          <small>${esc(item.path || item.label)} · ${esc(item.level)}${item.builtin ? ' · built-in' : ' · custom'}</small>
        </div>
        <div class="taxonomy-admin-item-actions">
          ${item.level === 'country' || item.level === 'state' ? `<button class="btn-pill btn-pill-secondary" type="button" data-tax-action="parent" data-item-id="${esc(item.id)}" data-parent-level="${esc(item.level)}" data-parent-label="${esc(item.label)}" data-parent-path="${esc(item.path || item.label)}">Use as parent${item.has_children ? ' · expand' : ''}</button>` : ''}
          <button class="btn-pill btn-pill-secondary" type="button" data-tax-action="save" data-item-id="${esc(item.id)}">Rename</button>
          <button class="btn-pill ${item.enabled ? 'btn-pill-secondary' : 'btn-pill-primary'}" type="button" data-tax-action="toggle" data-enabled="${item.enabled ? 'false' : 'true'}" data-item-id="${esc(item.id)}">${item.enabled ? 'Disable' : 'Enable'}</button>
        </div>
      </article>`).join('') : '<div class="taxonomy-admin-empty">No catalog items match this view.</div>';
  }

  async function loadTaxonomyAdminItems() {
    const panel = $('profileTaxonomyAdmin');
    if (!panel || !state.isAdmin) return;
    panel.hidden = false;
    const kind = $('taxonomyAdminKind')?.value || 'role';
    const query = $('taxonomyAdminSearch')?.value.trim() || '';
    const isLocation = kind === 'location';
    const flatForm = $('taxonomyFlatAddForm');
    const locationEditor = $('taxonomyLocationEditor');
    if (flatForm) flatForm.hidden = isLocation;
    if (locationEditor) locationEditor.hidden = !isLocation;
    const parent = taxonomyAdminParent;
    const parentLabel = $('taxonomyLocationParentLabel');
    const parentClear = $('taxonomyLocationParentClear');
    const levelLabel = $('taxonomyLocationLevelLabel');
    if (isLocation) {
      if (parentLabel) parentLabel.textContent = parent ? `${parent.level}: ${parent.path || parent.label}` : 'Top level · add a country';
      if (parentClear) parentClear.hidden = !parent;
      if (levelLabel) levelLabel.textContent = parent?.level === 'country' ? 'New state or region'
        : parent?.level === 'state' ? 'New city' : 'New country';
    }
    const status = $('taxonomyAdminStatus');
    if (status) status.textContent = 'Loading catalog…';
    const requestId = ++taxonomyAdminRequestId;
    const params = new URLSearchParams({ kind, q: query, limit: '50' });
    if (isLocation && !query && parent?.id) params.set('parent_id', parent.id);
    try {
      const response = await authClient.request(`/admin/profile-taxonomy/items?${params}`, { cache: 'no-store' });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Catalog could not be loaded (HTTP ${response.status}).`);
      if (requestId !== taxonomyAdminRequestId) return;
      const items = Array.isArray(data.items) ? data.items : [];
      renderTaxonomyAdminItems(items);
      if (status) status.textContent = `${items.length} item${items.length === 1 ? '' : 's'} shown${query ? ` for “${query}”` : ''}. Search to find more.`;
    } catch (error) {
      if (requestId !== taxonomyAdminRequestId) return;
      if (status) status.textContent = error.message || 'Catalog could not be loaded.';
      renderTaxonomyAdminItems([]);
    }
  }

  async function submitTaxonomyAdminItem(kind, label, parentId = null) {
    const response = await authClient.request('/admin/profile-taxonomy/items', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ kind, label, parent_id: parentId }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || `Item could not be added (HTTP ${response.status}).`);
    if (kind === 'location') invalidateLocationFilterCache();
    return data.item;
  }

  async function patchTaxonomyAdminItem(itemId, payload) {
    const response = await authClient.request(`/admin/profile-taxonomy/items/${encodeURIComponent(itemId)}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || `Item could not be updated (HTTP ${response.status}).`);
    if ($('taxonomyAdminKind')?.value === 'location') invalidateLocationFilterCache();
    return data.item;
  }

  async function loadRoleCategorySignals() {
    const mount = $('roleSignalItems');
    const status = $('roleSignalStatus');
    const categorySelect = $('roleSignalCategory');
    if (!state.isAdmin || !mount || !categorySelect) return;
    if (status) status.textContent = 'Loading category criteria…';
    try {
      const response = await authClient.request('/admin/profile-taxonomy/role-signals', { cache: 'no-store' });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Category criteria could not be loaded (HTTP ${response.status}).`);
      const categories = Array.isArray(data.categories) ? data.categories : [];
      const currentId = categorySelect.value;
      categorySelect.innerHTML = categories.filter(item => item.enabled).map(item =>
        `<option value="${esc(item.id)}">${esc(item.label)}</option>`
      ).join('');
      if (categories.some(item => item.id === currentId && item.enabled)) categorySelect.value = currentId;
      const categoryId = categorySelect.value;
      const selectedCategory = categories.find(item => item.id === categoryId);
      const inheritedLabels = data.legacy_category_children?.[selectedCategory?.label?.toLowerCase()] || [];
      const inherited = new Set(inheritedLabels.map(label => label.toLowerCase()));
      const appliesToCategory = item => item.category_id === categoryId
        || inherited.has(String(item.category || '').toLowerCase());
      const builtinSignals = (Array.isArray(data.builtin_signals) ? data.builtin_signals : []).filter(appliesToCategory);
      const builtinKeys = new Set(builtinSignals.map(item => `${item.category_id}|${item.kind}|${item.value.toLowerCase()}`));
      const activeSignals = (Array.isArray(data.signals) ? data.signals : []).filter(appliesToCategory);
      const activeBuiltins = activeSignals.filter(item => builtinKeys.has(`${item.category_id}|${item.kind}|${item.value.toLowerCase()}`));
      const customSignals = activeSignals.filter(item => !builtinKeys.has(`${item.category_id}|${item.kind}|${item.value.toLowerCase()}`));
      const legacy = (Array.isArray(data.legacy_title_mappings) ? data.legacy_title_mappings : [])
        .filter(item => item.category_id === categoryId || inherited.has(String(item.category || '').toLowerCase()))
        .map(item => ({ ...item, kind: 'title', legacy: true }));
      const customRows = [...customSignals, ...legacy];
      const editable = !inheritedLabels.length;
      const addForm = $('roleSignalAddForm');
      if (addForm) addForm.hidden = !editable;
      const inheritedNotice = $('roleSignalInheritedNotice');
      if (inheritedNotice) {
        inheritedNotice.hidden = !inheritedLabels.length;
        inheritedNotice.textContent = inheritedLabels.length
          ? `This compatibility category inherits rules from ${inheritedLabels.join(' and ')}. Choose one of those categories above to edit its criteria.`
          : '';
      }
      const explicitBuiltinRows = builtinSignals.length ? builtinSignals.map(item => `
        <article class="taxonomy-admin-row ${item.active ? '' : 'is-inactive'}">
          <div class="taxonomy-admin-item-meta"><strong>${esc(item.kind === 'title' ? 'Built-in title' : item.kind === 'skill' ? 'Built-in skill' : 'Built-in keyword')}${inheritedLabels.length ? ` · ${esc(item.category)}` : ''}</strong><small>${esc(item.value)}</small></div>
          <div class="taxonomy-admin-item-actions"><small>${item.active ? 'Active' : 'Reference only'}</small>${item.id && editable ? `<button class="btn-pill btn-pill-secondary" type="button" data-role-signal-delete="${esc(item.id)}">Remove</button>` : ''}</div>
        </article>`).join('') : '<div class="taxonomy-admin-empty">No explicit built-in signals for this category.</div>';
      const fallbacks = data.classifier_fallbacks || {};
      const appliesToSelected = item => inherited.has(item.category.toLowerCase())
        || item.category.toLowerCase() === selectedCategory?.label?.toLowerCase();
      const fallbackRows = [
        ...(fallbacks.title_patterns || []).filter(appliesToSelected)
          .map(item => ({ label: 'Title pattern', item, detail: item.pattern })),
        ...(fallbacks.description_evidence || []).filter(appliesToSelected)
          .map(item => ({ label: `Description evidence · weight ${item.weight}`, item, detail: item.pattern })),
        ...(fallbacks.category_name_matching || []).filter(appliesToSelected)
          .map(item => ({ label: 'Category-name fallback', item, detail: `Posting title contains “${item.category}”` })),
      ];
      if (selectedCategory?.label === 'Engineering (Unspecified)') {
        fallbackRows.push({
          label: 'Generic engineering fallback',
          item: fallbacks.generic_engineering_fallback || { active: true },
          detail: 'If no category matched and the title contains “engineer” or “engineering”, assign Engineering (Unspecified).',
        });
      }
      const fallbackMarkup = fallbackRows.length ? fallbackRows.map(row => `
        <article class="taxonomy-admin-row ${row.item.active ? '' : 'is-inactive'}">
          <div class="taxonomy-admin-item-meta"><strong>${esc(row.label)}${inheritedLabels.length ? ` · ${esc(row.item.category || '')}` : ''}</strong><small>${esc(row.detail)}</small></div>
          <div class="taxonomy-admin-item-actions"><small>${row.item.active ? 'Active' : 'Disabled by custom criteria'}</small></div>
        </article>`).join('') : '<div class="taxonomy-admin-empty">No code-based fallback rules for this category.</div>';
      const customMarkup = customRows.length ? customRows.map(item => `
        <article class="taxonomy-admin-row" data-role-signal-id="${esc(item.id)}" data-legacy="${item.legacy ? 'true' : 'false'}">
          <div class="taxonomy-admin-item-meta"><strong>${esc(item.kind === 'title' ? 'Custom title' : item.kind === 'skill' ? 'Custom skill' : 'Custom keyword')}${inheritedLabels.length ? ` · ${esc(item.category)}` : ''}</strong><small>${esc(item.value || item.title)}</small></div>
          <div class="taxonomy-admin-item-actions">${editable ? `<button class="btn-pill btn-pill-secondary" type="button" data-role-signal-delete="${esc(item.id)}">Remove</button>` : '<small>Inherited</small>'}</div>
        </article>`).join('') : '<div class="taxonomy-admin-empty">No custom criteria configured.</div>';
      mount.innerHTML = `
        <section class="taxonomy-role-signal-group">
          <h4>Built-in rules</h4>
          <p class="form-help-text">Explicit built-in signals and code-based classifier rules. Inactive items are shown for reference.</p>
          ${explicitBuiltinRows}${fallbackMarkup}
        </section>
        <section class="taxonomy-role-signal-group">
          <h4>Custom criteria</h4>
          ${customMarkup}
        </section>`;
      const restore = $('roleSignalRestore');
      if (restore) restore.hidden = !selectedCategory?.configured || !editable;
      if (status) status.textContent = inheritedLabels.length
        ? `${builtinSignals.length + fallbackRows.length} built-in rules inherited for ${selectedCategory?.label || 'this category'}.`
        : `${activeBuiltins.length} built-in signals active · ${customRows.length} custom criteria for ${selectedCategory?.label || 'this category'}${selectedCategory?.configured ? ' · code-based fallbacks disabled' : ''}.`;
    } catch (error) {
      if (status) status.textContent = error.message || 'Category criteria could not be loaded.';
      mount.replaceChildren();
    }
  }

  async function addRoleCategorySignal(payload) {
    const response = await authClient.request('/admin/profile-taxonomy/role-signals', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || `Criterion could not be saved (HTTP ${response.status}).`);
    return data.signal;
  }

  async function deleteRoleCategorySignal(signalId, legacy = false) {
    const path = legacy
      ? `/admin/profile-taxonomy/role-title-mappings/${encodeURIComponent(signalId)}`
      : `/admin/profile-taxonomy/role-signals/${encodeURIComponent(signalId)}`;
    const response = await authClient.request(path, { method: 'DELETE' });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || `Criterion could not be removed (HTTP ${response.status}).`);
  }

  async function restoreRoleCategoryDefaults(categoryId) {
    const response = await authClient.request(`/admin/profile-taxonomy/role-signals/category/${encodeURIComponent(categoryId)}`, { method: 'DELETE' });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || `Built-in criteria could not be restored (HTTP ${response.status}).`);
  }

  // =========================================================================
  // 7. Toast Notifications System
  // =========================================================================
  function showToast(message, type = 'info', duration = 3000) {
    const container = $('toastContainer');
    if (!container) return;

    const toast = document.createElement('div');
    toast.className = `toast-item toast-${type}`;
    const icon = type === 'success' ? SVG_ICONS.check : SVG_ICONS.checkCircle;
    toast.innerHTML = `${icon} <span>${esc(message)}</span>`;

    container.appendChild(toast);

    setTimeout(() => {
      toast.style.opacity = '0';
      toast.style.transform = 'translateY(6px)';
      toast.style.transition = 'all 160ms ease';
      setTimeout(() => toast.remove(), 180);
    }, duration);
  }

  // =========================================================================
  // 8. Navigation & Routing
  // =========================================================================
  function setupNavigation() {
    const navLinks = [...document.querySelectorAll('.sidebar-nav-container .nav-link-item, .mobile-tab-btn')];
    const pageViews = [...document.querySelectorAll('.workspace-page')];

    function moveOpportunityFeed(sectionId) {
      const layout = document.querySelector('.feed-split-layout');
      const placeholder = $('jobsFeedLayoutPlaceholder');
      const postsMount = $('hiringPostsFeedMount');
      if (!layout || !placeholder || !postsMount) return;
      if (sectionId === 'hiringPostsSection') {
        if (layout.parentElement !== postsMount) postsMount.appendChild(layout);
      } else if (layout.parentElement !== placeholder.parentElement) {
        placeholder.after(layout);
      }
    }

    function showSection(sectionId, updateRoute = true) {
      let target = $(sectionId) || $('jobsSection');
      if (!state.isAdmin && target.id === 'sourcesSection') {
        target = $('jobsSection');
        setPortalRoute('jobs');
      }
      const activeSectionChanged = state.activeSection !== target.id;
      if (activeSectionChanged) {
        if (state.feedStatusBySection[state.activeSection]) {
          state.feedStatusBySection[state.activeSection] = state.filters.status;
        }
        if (state.feedStatusBySection[target.id]) {
          state.filters.status = state.feedStatusBySection[target.id];
        }
      }
      state.activeSection = target.id;
      moveOpportunityFeed(target.id);
      syncFeedViewButtons();

      pageViews.forEach(view => {
        const active = view === target;
        view.classList.toggle('active-page', active);
      });

      navLinks.forEach(link => {
        const active = link.dataset.section === target.id;
        link.classList.toggle('active', active);
      });

      const titleEl = $('currentViewTitle');
      if (titleEl) {
        titleEl.textContent =
          target.id === 'jobsSection' ? 'Jobs Feed' :
          target.id === 'hiringPostsSection' ? 'Hiring Posts' :
          target.id === 'appliedSection' ? 'Applied Jobs' :
          target.id === 'careerProfileSection' ? 'Resume profile' :
          target.id === 'preferencesSection' ? 'Matching Preferences' :
          target.id === 'sourcesSection' ? 'Source Health' :
          target.id === 'accessSection' ? 'Account' : 'Jobs Feed';
      }

      if (target.id === 'appliedSection') {
        renderAppliedTable();
      } else if (target.id === 'careerProfileSection') {
        void loadCareerEvidence();
      } else if (target.id === 'preferencesSection' && state.isAdmin) {
        void loadTaxonomyAdminItems();
        void loadTaxonomyRequests();
        void loadRoleCategorySignals();
      } else if (target.id === 'sourcesSection') {
        renderSourceHealth();
        void loadSourceStatusTelemetry();
        loadOpenSourceTools();
      }

      // Workspace pages are their own scroll containers. Reset the selected
      // page when navigating so its remembered scroll position cannot reopen
      // Source Health or another section halfway down the page.
      if (activeSectionChanged) {
        target.scrollTop = 0;
        target.scrollLeft = 0;
        window.scrollTo(0, 0);
        if (target.id === 'jobsSection' || target.id === 'hiringPostsSection') {
          closeJobInspector();
          state.feedPage = 1;
          void loadJobsFeed({ refreshSummary: target.id === 'jobsSection' });
        }
      }

      if (updateRoute) {
        const route =
          target.id === 'appliedSection' ? 'applied' :
          target.id === 'hiringPostsSection' ? 'hiring-posts' :
          target.id === 'careerProfileSection' ? 'resume' :
          target.id === 'preferencesSection' ? 'preferences' :
          target.id === 'sourcesSection' ? 'sources' :
          target.id === 'accessSection' ? 'access' : 'jobs';
        setPortalRoute(route);
      }
    }

    window.showSection = showSection;

    navLinks.forEach(link => {
      link.addEventListener('click', e => {
        e.preventDefault();
        showSection(link.dataset.section, true);
      });
    });

    window.addEventListener('popstate', handlePortalRoute);
  }

  function handlePortalRoute() {
    const route = history.state?.route || 'jobs';
    if (route.startsWith('job/')) {
      window.showSection('jobsSection', false);
      void openJobFromRoute(route.slice(4));
    } else if (route === 'applied') {
      window.showSection('appliedSection', false);
    } else if (route === 'hiring-posts') {
      window.showSection('hiringPostsSection', false);
    } else if (route === 'resume') {
      window.showSection('careerProfileSection', false);
    } else if (route === 'preferences' || route === 'filters') {
      window.showSection('preferencesSection', false);
    } else if (route === 'sources') {
      window.showSection('sourcesSection', false);
    } else if (route === 'access' || route === 'settings') {
      window.showSection('accessSection', false);
    } else {
      window.showSection('jobsSection', false);
    }
  }

  function renderCareerEvidencePreview() {
    const container = $('careerEvidencePreview');
    if (!container) return;
    container.replaceChildren();
    const rows = ['resume', 'linkedin'].flatMap(source =>
      careerEvidencePending[source].map((item, index) => ({ source, index, item }))
    );
    container.hidden = rows.length === 0;
    for (const { source, index, item } of rows) {
      const label = document.createElement('label');
      label.className = 'career-evidence-item';
      const checkbox = document.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.checked = true;
      checkbox.dataset.careerSource = source;
      checkbox.dataset.careerIndex = String(index);
      const title = document.createElement('strong');
      title.textContent = `${item.kind.replaceAll('_', ' ')} · ${source === 'resume' ? 'Resume' : 'LinkedIn'} · ${item.source_ref || 'Extracted detail'}`;
      const content = document.createElement('p');
      content.textContent = item.text;
      label.append(checkbox, document.createTextNode(' '), title, content);
      container.appendChild(label);
    }
    const consented = Boolean($('careerEvidenceConsent')?.checked);
    document.querySelectorAll('[data-career-save-source]').forEach(button => {
      button.disabled = !consented || careerEvidencePending[button.dataset.careerSaveSource].length === 0;
    });
  }

  async function loadCareerEvidence() {
    const status = $('savedCareerEvidenceStatus');
    const container = $('savedCareerEvidenceList');
    if (!container) return;
    try {
      const response = await authClient.request('/career-profile/evidence', { cache: 'no-store' });
      if (response.status === 401) { window.location.reload(); return; }
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.detail || 'Could not load saved career evidence.');
      const items = Array.isArray(result.items) ? result.items : [];
      container.replaceChildren();
      if (!items.length) {
        if (status) status.textContent = 'No saved evidence yet. Upload a resume or LinkedIn export above to get started.';
        return;
      }
      for (const item of items) {
        const card = document.createElement('article');
        card.className = 'career-evidence-item';
        const title = document.createElement('strong');
        title.textContent = `${String(item.kind || 'other').replaceAll('_', ' ')} · ${item.source === 'resume' ? 'Resume' : 'LinkedIn'} · ${item.source_ref || 'Extracted detail'}`;
        const content = document.createElement('p');
        content.textContent = item.content || '';
        card.append(title, content);
        container.appendChild(card);
      }
      if (status) status.textContent = `${items.length} saved item${items.length === 1 ? '' : 's'} in your private career profile.`;
    } catch (error) {
      if (status) status.textContent = error.message || 'Could not load saved career evidence.';
    }
  }

  async function parseCareerProfileSource(source) {
    const input = $(source === 'resume' ? 'careerResumeFile' : 'careerLinkedInFile');
    const status = $('careerEvidenceStatus');
    const file = input?.files?.[0];
    if (!file) {
      if (status) status.textContent = source === 'resume' ? 'Choose a PDF or DOCX resume first.' : 'Choose a LinkedIn export ZIP first.';
      return;
    }
    const validName = source === 'resume' ? /\.(pdf|docx)$/i.test(file.name) : /\.zip$/i.test(file.name);
    const maxBytes = source === 'resume' ? 5 * 1024 * 1024 : 20 * 1024 * 1024;
    if (!validName || file.size > maxBytes) {
      if (status) status.textContent = source === 'resume'
        ? 'Choose a PDF or DOCX no larger than 5 MB.'
        : 'Choose a LinkedIn ZIP no larger than 20 MB.';
      return;
    }
    if (status) status.textContent = 'Extracting details locally…';
    const body = new FormData();
    body.append('file', file, file.name);
    try {
      const response = await authClient.request(`/career-profile/import/${source}`, { method: 'POST', body });
      if (response.status === 401) { window.location.reload(); return; }
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.detail || 'Could not extract this file.');
      careerEvidencePending[source] = Array.isArray(result.career_evidence) ? result.career_evidence : [];
      renderCareerEvidencePreview();
      if (status) status.textContent = careerEvidencePending[source].length
        ? `Found ${careerEvidencePending[source].length} reviewable details. Select what to keep, then confirm below.`
        : 'No career evidence was found in this file. You can still use your job preferences as before.';
      input.value = '';
    } catch (error) {
      if (status) status.textContent = error.message || 'Could not extract this file.';
    }
  }

  async function saveCareerProfileSource(source) {
    const status = $('careerEvidenceStatus');
    if (!$('careerEvidenceConsent')?.checked) {
      if (status) status.textContent = 'Review the retention notice and check the consent box before saving.';
      return;
    }
    const selected = [...document.querySelectorAll(`[data-career-source="${source}"]:checked`)]
      .map(input => careerEvidencePending[source][Number(input.dataset.careerIndex)])
      .filter(Boolean);
    try {
      const response = await authClient.request(`/career-profile/evidence/${source}`, {
        method: 'PUT', body: { confirmed: true, items: selected },
      });
      if (response.status === 401) { window.location.reload(); return; }
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.detail || 'Could not save career evidence.');
      careerEvidencePending[source] = [];
      renderCareerEvidencePreview();
      if (status) status.textContent = `${result.saved || 0} ${source === 'resume' ? 'resume' : 'LinkedIn'} evidence items saved.`;
      await loadCareerEvidence();
    } catch (error) {
      if (status) status.textContent = error.message || 'Could not save career evidence.';
    }
  }

  async function clearCareerEvidence() {
    if (!window.confirm('Delete all saved career evidence from your profile?')) return;
    const status = $('careerEvidenceStatus');
    try {
      const response = await authClient.request('/career-profile/evidence', { method: 'DELETE' });
      if (response.status === 401) { window.location.reload(); return; }
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.detail || 'Could not delete career evidence.');
      if (status) status.textContent = `${result.deleted || 0} saved items deleted.`;
      await loadCareerEvidence();
    } catch (error) {
      if (status) status.textContent = error.message || 'Could not delete career evidence.';
    }
  }

  // =========================================================================
  // 9. Opportunity Feed Rendering
  // =========================================================================
  function renderFeed() {
    const container = $('jobsListContainer');
    if (!container) return;
    const hiringPostsView = state.activeSection === 'hiringPostsSection';
    const feedNoun = hiringPostsView ? 'hiring posts' : 'opportunities';

    // The API applies filters and sorting before cutting the page.
    const jobs = state.jobs;
    const pagination = state.pagination || {
      page: state.feedPage, per_page: state.feedPageSize,
      total: jobs.length, total_pages: 1,
      has_previous: state.feedPage > 1, has_next: false,
    };
    const firstItem = jobs.length ? ((pagination.page - 1) * pagination.per_page) + 1 : 0;
    const lastItem = firstItem ? firstItem + jobs.length - 1 : 0;
    const countText = $('feedCountText');
    if (countText) {
      countText.innerHTML = 'Showing <b>' + firstItem +
        (lastItem > firstItem ? '–' + lastItem : '') +
        '</b> of <b>' + pagination.total + '</b> ' + feedNoun;
      if (state.personalizationPending && jobs.length) {
        countText.innerHTML += ' <span class="feed-personalization-inline" role="status">Refreshing match coverage; showing available results.</span>';
      }
    }
    const navBadge = $('jobsNavCount');
    if (navBadge && !hiringPostsView) navBadge.textContent = pagination.total;
    const hiringPostsNavBadge = $('hiringPostsNavCount');
    if (hiringPostsNavBadge) hiringPostsNavBadge.textContent = hiringPostsView ? pagination.total : hiringPostsNavBadge.textContent;
    updateFeedPagination(pagination);

    renderActiveFiltersBar();

    if (jobs.length === 0) {
      if (state.personalizationPending && !hiringPostsView) {
        container.innerHTML = `
          <div class="feed-personalization-wait" role="status" aria-live="polite">
            <span class="feed-personalization-spinner" aria-hidden="true"></span>
            <h3>Preparing your personalized jobs</h3>
            <p>${personalizationPollCount >= 12 ? 'This is taking longer than usual. Use Sync to check again.' : 'We’re checking recent listings against your roles and skills. This runs in the background.'}</p>
          </div>`;
        return;
      }
      const relevantView = !state.isAdmin && state.filters.status === 'all';
      const hasActiveFilters = Boolean(
        state.filters.search || state.filters.source || state.filters.minScore > 0 ||
        state.filters.maxAge !== 72 || state.filters.alertableOnly ||
        state.filters.locations.length || state.filters.workModes.length ||
        state.filters.roleCategory.length || state.filters.experienceBand || state.filters.status === 'matched'
      );
      container.innerHTML = `
        <div style="text-align:center;padding:48px 24px;color:var(--text-muted);display:flex;flex-direction:column;align-items:center;gap:12px;">
          <svg class="icon icon-lg" viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"></circle><line x1="21" x2="16.65" y1="21" y2="16.65"></line></svg>
          <h3 style="font-size:14px;color:var(--text-primary);font-weight:600;">${relevantView ? `No background-relevant ${feedNoun} found` : hasActiveFilters ? `No matching ${feedNoun} found` : `No ${feedNoun} in this time window`}</h3>
          <p style="font-size:12.5px;color:var(--text-muted);max-width:320px;">${relevantView ? `No recent ${feedNoun} match your selected roles or skills.` : hasActiveFilters ? `No ${feedNoun} meet your active search and filter criteria.` : 'Try a wider freshness range or check back after the next source refresh.'}</p>
          ${hasActiveFilters ? '<button type="button" class="btn-action-primary" id="resetFiltersEmptyBtn" style="margin-top:4px;">Clear all filters</button>' : ''}
        </div>`;
      const resetBtn = $('resetFiltersEmptyBtn');
      if (resetBtn) resetBtn.onclick = clearAllFilters;
      return;
    }

    // Render Opportunity Rows
    const rows = document.createElement('template');
    rows.innerHTML = jobs.map(job => {
      const ts = jobTimestamp(job);
      const isSelected = String(state.selectedJobId) === String(job.id);
      const applied = isJobApplied(job.id);
      const showRelevantInsteadOfMatch = !state.isAdmin
        && state.filters.status === 'all'
        && job.background_relevant
        && !job.likely_match;
      const scoreTier = showRelevantInsteadOfMatch ? 'norm' : getScoreTierClass(job.match_score);
      const experienceProvenanceLabel = ({
        employer_stated: 'Employer-stated',
        description: 'From description',
        inferred: 'Text inference',
      })[job.experience_provenance] || '';
      const experienceEvidenceTitle = experienceProvenanceLabel
        ? 'Experience source: ' + experienceProvenanceLabel
          + '; rule-based evidence strength: ' + job.experience_confidence
        : 'Experience source or confidence unavailable';

      const alertableBadge = state.isAdmin && job.alertable
        ? `<span class="tag-alertable-compact" title="${esc((job.alertability_reasons || []).join('; '))}">ALERTABLE</span>`
        : '';
      const notificationStatus = String(job.notification_status || 'not_eligible').toLowerCase();
      const configuredThreshold = state.config?.match_threshold ?? 55;
      const qualifiesForAlertPolicy = job.likely_match && job.match_score >= configuredThreshold;
      const notificationTooltip = [
        ...(job.notification_decision_reasons || []),
        ...(job.notification_last_error ? [`Delivery error: ${job.notification_last_error}`] : []),
      ].join('; ') || (job.alertability_reasons || []).join('; ');
      let notificationBadge = '';
      if (state.isAdmin && qualifiesForAlertPolicy) {
        if (notificationStatus === 'sent') {
          notificationBadge = `<span class="tag-alertable-compact" title="Telegram sent${job.notification_sent_at ? ` at ${esc(fmtTimestamp(job.notification_sent_at))}` : ''}">TELEGRAM SENT</span>`;
        } else if (notificationStatus === 'queued' || notificationStatus === 'sending') {
          notificationBadge = `<span class="tag-alertable-compact" title="${esc(notificationTooltip || 'Eligible opportunity queued for Telegram')}">TELEGRAM QUEUED</span>`;
        } else if (notificationStatus === 'failed') {
          notificationBadge = `<span class="tag-applied-compact" title="${esc(notificationTooltip || 'Telegram delivery failed')}">TELEGRAM FAILED</span>`;
        } else if (notificationStatus === 'suppressed') {
          notificationBadge = `<span class="tag-applied-compact" title="${esc(notificationTooltip || 'Suppressed by freshness or canonical-opportunity policy')}">NOT ALERTED</span>`;
        } else if (notificationStatus === 'pending' && job.alertable) {
          notificationBadge = `<span class="tag-alertable-compact" title="${esc(notificationTooltip || 'Waiting for the next notification decision cycle')}">TELEGRAM PENDING</span>`;
        } else if (!job.alertable) {
          const alertabilityText = (job.alertability_reasons || []).join('; ');
          const label = alertabilityText.toLowerCase().includes('disabled') ? 'TELEGRAM OFF' : 'NOT ALERTABLE';
          notificationBadge = `<span class="tag-applied-compact" title="${esc(notificationTooltip || alertabilityText || 'Does not pass notification policy')}">${label}</span>`;
        } else if (notificationStatus === 'not_eligible') {
          notificationBadge = `<span class="tag-applied-compact" title="No notification-ledger entry found for this job">NO ALERT RECORD</span>`;
        }
      }
      const appliedBadge = applied
        ? `<span class="tag-applied-compact">APPLIED</span>`
        : '';

      const reasons = !job.likely_match && state.filters.status === 'all'
        ? (job.relevance_reasons?.length ? job.relevance_reasons : (job.match_reasons || []))
        : (job.match_reasons || []);
      const skills = job.skills_detected || [];
      const staleNotice = staleJobNotice(job);

      const signalsList = [];
      const roleCategories = Array.isArray(job.role_categories) && job.role_categories.length
        ? job.role_categories : (job.role_category ? [job.role_category] : []);
      roleCategories.slice(0, 3).forEach(category => {
        signalsList.push(`<span class="signal-pill signal-role">${esc(category)}</span>`);
      });
      if (roleCategories.length > 3) signalsList.push(`<span class="signal-pill signal-role" title="${esc(roleCategories.slice(3).join(', '))}">+${roleCategories.length - 3} categories</span>`);
      skills.slice(0, 3).forEach(s => {
        signalsList.push(`<span class="signal-pill signal-skill">${esc(s)}</span>`);
      });
      reasons.slice(0, 3).forEach(r => {
        const formatted = formatIntelligenceReason(r);
        if (formatted.text && !skills.includes(r)) {
          signalsList.push(`<span class="signal-pill signal-${formatted.type}">${esc(formatted.text)}</span>`);
        }
      });

      const signalsHtml = signalsList.slice(0, 4).join('');
      const sourceAttribution = {
        hackernews: { label: 'Hacker News', host: /^news\.ycombinator\.com$/i, path: /^\/item$/i },
        remoteok: { label: 'Remote OK', host: /^(?:www\.)?remoteok\.com$/i, path: /^\/remote-jobs\//i },
        himalayas: { label: 'Himalayas', host: /^himalayas\.app$/i, path: /^\/companies\//i },
        weworkremotely: { label: 'We Work Remotely', host: /^weworkremotely\.com$/i, path: /^\/remote-jobs\//i },
        jobicy: { label: 'Jobicy', host: /^jobicy\.com$/i, path: /^\/jobs\//i },
      }[String(job.source || '').toLowerCase()];
      let sourceLabelHtml = esc(displayJobSource(job));
      if (sourceAttribution) {
        const candidate = String(job.source_details?.listing_url || job.url || '');
        try {
          const attributionUrl = new URL(candidate);
          if (attributionUrl.protocol === 'https:'
              && sourceAttribution.host.test(attributionUrl.hostname)
              && sourceAttribution.path.test(attributionUrl.pathname)) {
            sourceLabelHtml = `<a href="${esc(attributionUrl.href)}" target="_blank" rel="noopener">${esc(sourceAttribution.label)}</a>`;
          }
        } catch (_) { /* Fall back to the plain source label for malformed URLs. */ }
      }

      const isHiringPost = hiringPostsView && String(job.source || '').toLowerCase() === 'hackernews';
      const hiringPostApplyUrl = isHiringPost
        ? String(job.source_details?.apply_url || '')
        : '';
      const actionUrl = isHiringPost
        ? (hiringPostApplyUrl || job.source_details?.listing_url || job.url)
        : job.url;
      const actionLabel = isHiringPost && !hiringPostApplyUrl ? 'Read post' : 'Apply Direct';

      return `
        <article class="opportunity-row ${isSelected ? 'is-selected' : ''} ${job.alertable ? 'is-alertable' : ''}" data-job-id="${esc(job.id)}" tabindex="0" role="article" aria-label="${esc(job.title)} at ${esc(job.company)}">
          <div class="opportunity-score-col score-tier-${scoreTier}">
            <span class="score-display-num">${showRelevantInsteadOfMatch ? '—' : `${job.match_score}%`}</span>
            <span class="score-display-label"${showRelevantInsteadOfMatch ? ` title="${esc(job.relevance_reasons.join('; ') || 'Relevant to your selected roles or skills, but below the full match criteria.')}"` : ''}>${showRelevantInsteadOfMatch ? 'RELEVANT' : 'MATCH'}</span>
            ${alertableBadge}
            ${notificationBadge}
            ${appliedBadge}
          </div>

          <div class="opportunity-main-col">
            <div class="opportunity-headline-row">
              <span class="opportunity-title">${esc(job.title)}</span>
              <span class="opportunity-source-text">${sourceLabelHtml}${job.canonical_opportunity_id ? ' · Multi-Source' : ''}</span>
            </div>
            <div class="opportunity-company-row">
              <span class="opportunity-company">${esc(job.company)}</span>
            </div>
            <div class="opportunity-meta-row">
              <span class="meta-item">${SVG_ICONS.mapPin} ${esc(job.location)}</span>
              <span class="meta-dot">·</span>
              <span class="meta-item" title="${esc(experienceEvidenceTitle)}">${SVG_ICONS.graduationCap} ${esc(job.experience_label)}${experienceProvenanceLabel ? '<span class="experience-provenance-label">' + esc(experienceProvenanceLabel) + '</span>' : ''}</span>
              <span class="meta-dot">·</span>
              <span class="meta-item">${SVG_ICONS.clock} ${esc(fmtAge(ts))}</span>
            </div>
            ${staleNotice ? `<div class="job-stale-banner" role="status">${esc(staleNotice)}</div>` : ''}
            ${signalsHtml ? `<div class="opportunity-signals-row">${signalsHtml}</div>` : ''}
          </div>

          <div class="opportunity-actions-col">
            <a href="${esc(actionUrl)}" target="_blank" rel="noopener" class="btn-action-primary" data-job-id="${esc(job.id)}" title="${isHiringPost && !hiringPostApplyUrl ? 'Read the original hiring post' : 'Apply directly on source website'}">
              <span>${actionLabel}</span> ${SVG_ICONS.arrowUpRight}
            </a>
            <button type="button" class="btn-action-secondary ${applied ? 'is-applied' : ''} btn-action-applied" data-job-id="${esc(job.id)}" title="Track application">
              ${applied ? SVG_ICONS.check : SVG_ICONS.checkCircle}
              <span>${applied ? 'Applied' : 'Mark Applied'}</span>
            </button>
          </div>
        </article>
      `;
    }).join('');

    const existing = new Map(Array.from(container.children, row => [row.dataset.jobId, row]));
    const incoming = Array.from(rows.content.children);
    const ids = new Set(incoming.map(row => row.dataset.jobId));
    for (const row of Array.from(container.children)) {
      if (!ids.has(row.dataset.jobId)) row.remove();
    }
    let cursor = container.firstElementChild;
    for (const row of incoming) {
      const current = existing.get(row.dataset.jobId);
      if (current) {
        if (current === cursor) cursor = cursor.nextElementSibling;
        else container.insertBefore(current, cursor);
        if (!current.isEqualNode(row)) {
          current.className = row.className;
          current.setAttribute('aria-label', row.getAttribute('aria-label'));
          Array.from(row.children).forEach((section, index) => {
            const previous = current.children[index];
            if (!previous.isEqualNode(section)) previous.replaceWith(section);
          });
        }
      } else {
        container.insertBefore(row, cursor);
      }
    }
  }

  function updateFeedPagination(pagination) {
    const nav = $('feedPagination');
    const label = $('feedPageLabel');
    const previous = $('previousJobsPageBtn');
    const next = $('nextJobsPageBtn');
    if (!nav || !label || !previous || !next) return;
    const controls = nav.querySelector('.feed-pagination-controls');
    if (!controls) return;
    const totalPages = Math.max(1, Number(pagination.total_pages || 0));
    nav.hidden = false;
    controls.hidden =
      Number(pagination.total || 0) <= Number(pagination.per_page || state.feedPageSize);
    label.textContent = 'Page ' + pagination.page + ' of ' + totalPages;
    previous.disabled = !pagination.has_previous;
    next.disabled = !pagination.has_next;
  }

  function renderActiveFiltersBar() {
    const bar = $('activeFiltersBar');
    if (!bar) return;

    const tags = [];
    if (state.filters.search) {
      tags.push(`Query: "${esc(state.filters.search)}"`);
    }
    if (state.filters.status === 'matched') tags.push('View: Matched');
    else if (state.activeSection === 'hiringPostsSection') {
      tags.push(state.isAdmin ? 'View: All posts' : 'View: All relevant posts');
    }
    else if (!state.isAdmin) tags.push('View: All relevant');
    if (state.filters.roleCategory.length) tags.push(`Roles: ${esc(state.filters.roleCategory.join(', '))}`);
    if (state.filters.experienceBand) {
      const labels = {
        entry: 'Entry level · 0 to <1 yrs',
        junior: 'Junior · 1 to <3 yrs',
        mid: 'Mid level · 3 to <6 yrs',
        senior: 'Senior · 6+ yrs',
        unknown: 'Experience not specified',
      };
      tags.push(`Experience: ${labels[state.filters.experienceBand] || esc(state.filters.experienceBand)}`);
    }
    if (state.filters.source) {
      tags.push(`Source: ${esc(state.filters.source)}`);
    }
    if (state.filters.minScore > 0) {
      tags.push(`Score &ge; ${state.filters.minScore}%`);
    }
    if (state.filters.maxAge > 0 && state.filters.maxAge < 72) {
      tags.push(`Age &le; ${state.filters.maxAge}h`);
    }
    if (state.filters.alertableOnly) {
      tags.push('Alertable Only');
    }
    if (state.filters.locations.length) {
      tags.push(`Locations: ${esc(state.filters.locations.join(', '))}`);
    }
    if (state.filters.workModes.length) {
      tags.push(`Work mode: ${esc(state.filters.workModes.map(value => ({ remote: 'Remote', hybrid: 'Hybrid', onsite: 'On-site' }[value] || value)).join(', '))}`);
    }

    if (tags.length === 0) {
      bar.innerHTML = '';
      return;
    }

    bar.innerHTML = tags.map(t => `<span class="active-pill">${t}</span>`).join('') +
      `<button type="button" class="clear-all-link" id="clearAllFiltersBtn">Clear all</button>`;

    const clearBtn = $('clearAllFiltersBtn');
    if (clearBtn) clearBtn.onclick = clearAllFilters;
  }

  function clearAllFilters() {
    state.filters.search = '';
    state.filters.status = 'matched';
    if (state.feedStatusBySection[state.activeSection]) {
      state.feedStatusBySection[state.activeSection] = 'matched';
    }
    state.filters.roleCategory = [];
    state.filters.experienceBand = '';
    state.filters.locations = [];
    state.filters.workModes = [];
    state.filters.source = '';
    state.filters.minScore = 0;
    state.filters.maxAge = 72;
    state.filters.sort = 'newest';
    state.filters.alertableOnly = false;
    syncFeedViewButtons();
    dropdowns.roleCategory?.setValue([]);
    dropdowns.experienceBand?.setValue('');

    $('searchInput').value = '';
    $('searchClearBtn').style.display = 'none';

    dropdowns.source?.setValue('', false);
    if (dropdowns.location) {
      dropdowns.location.locationQuery = '';
      dropdowns.location.setValues([], []);
    }
    dropdowns.score?.setValue('0', false);
    dropdowns.age?.setValue('72', false);
    dropdowns.sort?.setValue('newest', false);

    $('toggleAlertable').classList.remove('active');
    $('toggleAlertable').setAttribute('aria-pressed', 'false');

    state.feedPage = 1;
    loadJobsFeed();
  }

  // =========================================================================
  // 10. Inspector Research Pane Logic
  // =========================================================================
  async function openJobFromRoute(id) {
    if (!/^\d+$/.test(id)) return;
    const onFeed = state.jobs.find(job => job.id === id);
    if (onFeed) {
      showJobInspector(onFeed, false);
      return;
    }

    const route = history.state?.route;
    try {
      const response = await authClient.request(`/jobs/${id}`, { cache: 'no-store' });
      if (!response.ok) throw new Error(response.status === 404 ? 'Job not found.' : 'Could not open the job.');
      const job = normalizeJob(await response.json());
      if (history.state?.route === route) showJobInspector(job, false);
    } catch (error) {
      if (history.state?.route === route) showToast(error.message, 'error', 5000);
    }
  }

  function showJobInspector(job, updateRoute = true) {
    if (!job) return;

    state.selectedJobId = String(job.id);

    document.querySelectorAll('.opportunity-row').forEach(row => {
      const active = row.dataset.jobId === String(job.id);
      row.classList.toggle('is-selected', active);
    });

    const pane = $('jobInspector');
    if (!pane) return;

    pane.classList.remove('is-hidden');

    $('inspSource').textContent = displayJobSource(job);
    $('inspPostedAgo').textContent = fmtAge(jobTimestamp(job));
    $('inspTitle').textContent = job.title;
    $('inspCompany').textContent = job.company;
    $('inspScore').textContent = `${job.match_score}%`;
    const inspectorExperienceSource = ({
      employer_stated: 'Employer-stated',
      description: 'From description',
      inferred: 'Text inference',
    })[job.experience_provenance] || 'Source unknown';
    const inspectorExperienceConfidence = job.experience_confidence !== 'unknown'
      ? ' · ' + job.experience_confidence + ' evidence'
      : '';
    $('inspExperience').textContent = job.source === 'instahyre' && !job.description && job.experience_provenance === 'unknown'
      ? 'Pending verification'
      : job.experience_label + ' · ' + inspectorExperienceSource + inspectorExperienceConfidence;
    $('inspLocation').textContent = job.location;
    $('inspWorkMode').textContent = job.work_mode;
    $('inspSourcePosted').textContent = fmtTimestamp(job.source_posted_at, job.posted_precision);
    $('inspDiscovered').textContent = fmtTimestamp(job.discovered_at, 'minute');

    const alertBadge = $('inspAlertabilityBadge');
    if (alertBadge) {
      alertBadge.textContent = job.alertable ? 'High Priority Alert' : 'Standard Match';
      alertBadge.style.color = job.alertable ? 'var(--status-success)' : 'var(--text-muted)';
    }

    const applyBtn = $('inspApplyBtn');
    if (applyBtn) {
      applyBtn.href = job.url || '#';
    }

    const staleNotice = $('inspStaleNotice');
    if (staleNotice) {
      const notice = staleJobNotice(job);
      staleNotice.hidden = !notice;
      staleNotice.textContent = notice;
    }

    const copyBtn = $('inspCopyBtn');
    if (copyBtn) {
      copyBtn.onclick = () => {
        navigator.clipboard.writeText(job.url || window.location.href);
        showToast('Opportunity link copied to clipboard', 'success');
      };
    }

    updateInspectorAppliedButton(job);

    const reasonsContainer = $('inspReasonsList');
    if (reasonsContainer) {
      const reasons = job.match_reasons || [];
      const alertReasons = job.alertability_reasons || [];
      const combined = [
        ...reasons.map(r => formatIntelligenceReason(r)),
        ...alertReasons.map(r => ({ text: r, type: 'neutral', icon: '•' })),
      ].filter(x => Boolean(x.text));

      if (combined.length === 0) {
        reasonsContainer.innerHTML = '<div style="font-size:12px;color:var(--text-muted);">No explicit match reasons recorded.</div>';
      } else {
        reasonsContainer.innerHTML = combined.map(item => `
          <div class="reason-bullet-row">
            <span class="reason-icon-check" style="color:${item.type === 'success' ? 'var(--status-success)' : item.type === 'warning' ? 'var(--status-warning)' : 'var(--text-muted)'};">${item.icon}</span>
            <span>${esc(item.text)}</span>
          </div>
        `).join('');
      }
    }

    const skillsContainer = $('inspSkillsContainer');
    const skillsCount = $('inspSkillsCount');
    if (skillsContainer && skillsCount) {
      const skills = job.skills_detected || [];
      skillsCount.textContent = `${skills.length} detected`;
      skillsContainer.innerHTML = skills.length > 0
        ? skills.map(s => `<span class="signal-pill signal-skill">${esc(s)}</span>`).join('')
        : '<span style="font-size:12px;color:var(--text-muted);">No configured skills detected.</span>';
    }

    renderSourceDetails(job);

    const descEl = $('inspDescription');
    const descTitleEl = $('inspDescriptionTitle');
    if (descEl) {
      const sourceDescription = job.description || 'The source did not expose a full description in this scan. Use the Apply Direct link to view the complete posting.';
      const description = getDisplayJobDescription(job, sourceDescription);
      if (descriptionContainsHtml(description)) {
        descEl.replaceChildren(renderHtmlDescription(description));
      } else if (job.description_format === 'markdown') {
        descEl.innerHTML = renderMarkdownDescription(description);
      } else {
        descEl.replaceChildren(renderPlainJobDescription(description));
      }

      const jobId = String(job.id);
      if (job.source === 'linkedin' && !/\bJD:\s*\S/i.test(job.description || '')) {
        descEl.setAttribute('aria-busy', 'true');
        if (!linkedinDetailRequests.has(jobId)) {
          linkedinDetailRequests.add(jobId);
          void (async () => {
            try {
              const response = await authClient.request(`/jobs/${encodeURIComponent(jobId)}`, { cache: 'no-store' });
              if (!response.ok) throw new Error('LinkedIn details could not be loaded.');
              const detailedJob = normalizeJob(await response.json());
              if (!detailedJob || !/\bJD:\s*\S/i.test(detailedJob.description || '')) {
                if (detailedJob?.source_details?.linkedin_detail_fetch_status === 'rate_limited') {
                  const seconds = Number(detailedJob.source_details.linkedin_detail_retry_after_seconds);
                  const retryMessage = Number.isFinite(seconds) && seconds > 0
                    ? `Try again in about ${Math.ceil(seconds / 60)} minutes, or open Apply Direct.`
                    : 'Try again later, or open Apply Direct.';
                  if (state.selectedJobId === jobId && descEl.isConnected) {
                    descEl.removeAttribute('aria-busy');
                    if (descTitleEl) descTitleEl.textContent = 'LinkedIn Description Status';
                    descEl.textContent = `LinkedIn is temporarily limiting access to the full job description. The data received so far does not include the full JD. ${retryMessage} Open Apply Direct to read the original posting.`;
                  }
                  return;
                }
                throw new Error('LinkedIn did not return the full job description.');
              }

              const index = state.jobs.findIndex(item => item.id === jobId);
              if (index >= 0) state.jobs[index] = detailedJob;
              if (state.selectedJobId === jobId) showJobInspector(detailedJob, false);
            } catch (_error) {
              if (state.selectedJobId === jobId && descEl.isConnected) {
                descEl.removeAttribute('aria-busy');
                if (descTitleEl) descTitleEl.textContent = 'LinkedIn Description Status';
                descEl.textContent = 'The full LinkedIn description could not be loaded. Open Apply Direct to read the original posting.';
              }
            } finally {
              linkedinDetailRequests.delete(jobId);
            }
          })();
        }
      } else {
        descEl.removeAttribute('aria-busy');
      }
    }

    if (updateRoute) {
      setPortalRoute(`job/${encodeURIComponent(job.id)}`);
    }
  }

  function renderMarkdownDescription(markdown) {
    const lines = String(markdown || '').replace(/\r\n?/g, '\n').split('\n');
    const blocks = [];

    const inline = value => {
      let html = esc(value);
      html = html.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
        '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
      html = html.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
      html = html.replace(/\*(.+?)\*/g, '<em>$1</em>');
      const tick = String.fromCharCode(96);
      const codePattern = new RegExp(tick + '([^' + tick + ']+)' + tick, 'g');
      html = html.replace(codePattern, '<code>$1</code>');
      return html;
    };

    const isBullet = line => /^\s*[-*+]\s+/.test(line);
    const isNumbered = line => /^\s*\d+[.)]\s+/.test(line);
    const isHeading = line => /^\s*#{1,4}\s+/.test(line);

    let index = 0;
    while (index < lines.length) {
      const line = lines[index].trim();
      if (!line) {
        index += 1;
        continue;
      }

      if (isHeading(line)) {
        const heading = line.replace(/^#{1,4}\s+/, '');
        blocks.push('<h4>' + inline(heading) + '</h4>');
        index += 1;
        continue;
      }

      if (isBullet(line)) {
        const items = [];
        while (index < lines.length && isBullet(lines[index])) {
          const item = lines[index].replace(/^\s*[-*+]\s+/, '');
          items.push('<li>' + inline(item) + '</li>');
          index += 1;
        }
        blocks.push('<ul>' + items.join('') + '</ul>');
        continue;
      }

      if (isNumbered(line)) {
        const items = [];
        while (index < lines.length && isNumbered(lines[index])) {
          const item = lines[index].replace(/^\s*\d+[.)]\s+/, '');
          items.push('<li>' + inline(item) + '</li>');
          index += 1;
        }
        blocks.push('<ol>' + items.join('') + '</ol>');
        continue;
      }

      const paragraph = [line];
      index += 1;
      while (
        index < lines.length &&
        lines[index].trim() &&
        !isHeading(lines[index]) &&
        !isBullet(lines[index]) &&
        !isNumbered(lines[index])
      ) {
        paragraph.push(lines[index].trim());
        index += 1;
      }
      blocks.push('<p>' + paragraph.map(inline).join(' ') + '</p>');
    }

    return blocks.join('');
  }

  function renderPlainJobDescription(value) {
    const fragment = document.createDocumentFragment();
    let text = String(value || '')
      .replace(/\r\n?/g, '\n')
      .replace(/\u00a0/g, ' ')
      .replace(/[ \t]*•[ \t]*/g, '\n• ');

    const headings = [
      'Key Responsibilities', 'Basic Qualifications', 'Preferred Qualifications',
      'Minimum Qualifications', 'What You Will Do', 'What You’ll Do',
      "What You'll Do", 'What We’re Looking For', "What We're Looking For",
      'About the Role', 'About the Job', 'About Us', 'Position Summary',
      'Responsibilities', 'Requirements', 'Qualifications', 'Nice to Have',
      'What You’ll Bring', "What You'll Bring", 'Who You Are', 'Your Impact',
      'Required Skills', 'Education', 'Benefits', 'Our Mission', 'Why Join Us',
    ];
    const headingPattern = headings
      .slice()
      .sort((a, b) => b.length - a.length)
      .map(label => label.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
      .join('|');

    // Split section names that were flattened into the preceding paragraph.
    text = text.replace(
      new RegExp(`\\s+(?=(?:About the Role|About the Job|About Us|Position Summary)\\b)`, 'gi'),
      '\n\n',
    );
    text = text.replace(
      new RegExp(`\\s+(?=(?:${headingPattern})(?:\\s*[:—–-]\\s*|\\s*\\n|\\s*$))`, 'gi'),
      '\n\n',
    );
    // Keep a recognizable heading on its own line even when the source omits
    // punctuation, e.g. "About the Role We're looking for...".
    text = text.replace(
      /(^|\n)(About the Role|About the Job|About Us|Position Summary)\s+(?=\S)/gim,
      '$1$2\n',
    );

    const lines = text.split('\n').map(line => line.trim()).filter(Boolean);
    let list = null;
    const flushList = () => {
      if (list) fragment.appendChild(list);
      list = null;
    };
    const isBullet = line => /^(?:•|[-*+])\s+/.test(line);

    for (const line of lines) {
      if (isBullet(line)) {
        if (!list) list = document.createElement('ul');
        const item = document.createElement('li');
        item.textContent = line.replace(/^(?:•|[-*+])\s+/, '');
        list.appendChild(item);
        continue;
      }
      flushList();
      const heading = line.replace(/\s*[:—–-]+\s*$/, '');
      if (headings.some(label => label.toLowerCase() === heading.toLowerCase())) {
        const element = document.createElement('h4');
        element.textContent = heading;
        fragment.appendChild(element);
      } else {
        const paragraph = document.createElement('p');
        paragraph.textContent = line;
        fragment.appendChild(paragraph);
      }
    }
    flushList();
    return fragment;
  }

  function getDisplayJobDescription(job, description) {
    const text = String(description || '');
    if (job?.source !== 'linkedin') return text;

    const marker = /\bJD:\s*/i.exec(text);
    if (marker) {
      const detail = text.slice(marker.index + marker[0].length).trim();
      if (detail && (job.source_details?.linkedin_details_fetched_at || descriptionContainsHtml(detail))) {
        return detail;
      }
    }

    // Older rows stored the cooldown diagnostic inside the description field.
    // Do not present that diagnostic or the repeated search-card text as a JD.
    if (/temporarily limiting full-description requests|full-description requests.*cooldown/i.test(text)) {
      return 'LinkedIn limited access to this full description. Break-up will retry after the cooldown; open Apply Direct to read the original posting meanwhile.';
    }

    // LinkedIn enrichment appends the full employer description after a "JD:" marker.
    // Hide the repeated search-card summary that precedes it in older stored rows.
    if (!marker) return text;
    const detail = text.slice(marker.index + marker[0].length).trim();
    if (!detail) return text;
    return job.source_details?.linkedin_details_fetched_at || descriptionContainsHtml(detail)
      ? detail
      : text;
  }

  function descriptionContainsHtml(value) {
    const text = String(value || '');
    const decoded = decodeHtmlEntities(text);
    const htmlTag = /<\/?(?:a|article|blockquote|br|div|h[1-6]|hr|li|ol|p|pre|section|span|strong|b|em|i|u|ul|table|thead|tbody|tr|td|th)\b[^>]*>/i;
    return htmlTag.test(text) || htmlTag.test(decoded);
  }

  function decodeHtmlEntities(value) {
    const decoder = document.createElement('textarea');
    decoder.innerHTML = String(value || '');
    return decoder.value;
  }

  function renderHtmlDescription(html) {
    const parsed = new DOMParser().parseFromString(decodeHtmlEntities(html), 'text/html');
    const fragment = document.createDocumentFragment();
    const droppedTags = new Set([
      'EMBED', 'IFRAME', 'MATH', 'NOSCRIPT', 'OBJECT', 'SCRIPT', 'STYLE', 'SVG', 'TEMPLATE',
    ]);
    const safeTags = {
      A: 'a', ARTICLE: 'div', B: 'strong', BLOCKQUOTE: 'blockquote', BR: 'br',
      CODE: 'code', DEL: 's', DIV: 'div', EM: 'em', H1: 'h4', H2: 'h4', H3: 'h4',
      H4: 'h4', H5: 'h4', H6: 'h4', HR: 'hr', I: 'em', LI: 'li', OL: 'ol',
      P: 'p', PRE: 'pre', SECTION: 'div', S: 's', SPAN: 'span', STRONG: 'strong',
      TABLE: 'table', TBODY: 'tbody', TD: 'td', TH: 'th', THEAD: 'thead', TR: 'tr',
      U: 'u', UL: 'ul',
    };

    const copySafeNode = (source, parent) => {
      if (source.nodeType === 3) {
        parent.appendChild(document.createTextNode(source.nodeValue || ''));
        return;
      }
      if (source.nodeType !== 1) return;

      const sourceTag = source.tagName;
      if (droppedTags.has(sourceTag)) return;
      const targetTag = safeTags[sourceTag];
      if (!targetTag) {
        source.childNodes.forEach(child => copySafeNode(child, parent));
        return;
      }

      const target = document.createElement(targetTag);
      if (sourceTag === 'A') {
        const href = source.getAttribute('href');
        try {
          const safeUrl = new URL(href || '');
          if (safeUrl.protocol === 'http:' || safeUrl.protocol === 'https:') {
            target.href = safeUrl.href;
            target.target = '_blank';
            target.rel = 'noopener noreferrer';
          }
        } catch {
          // Keep the link text but discard malformed or non-web destinations.
        }
      }
      parent.appendChild(target);
      source.childNodes.forEach(child => copySafeNode(child, target));
    };

    parsed.body.childNodes.forEach(child => copySafeNode(child, fragment));
    return fragment;
  }

  function renderSourceDetails(job) {
    const section = $('inspSourceDetailsSection');
    const title = $('inspSourceDetailsTitle');
    const metaContainer = $('inspSourceDetailsMeta');
    const skillsContainer = $('inspSourceKeySkills');
    if (!section || !metaContainer || !skillsContainer) return;
    const sourceLabel = displayJobSource(job) || sourceLabels[job.source];
    if (title) title.textContent = sourceLabel ? `${sourceLabel} Listing Details` : 'Listing Details';

    const details = job.source_details || {};
    const sourceHeading = $('inspSourceDetailsHeading');
    if (sourceHeading) sourceHeading.textContent = `${displayJobSource(job)} Listing Details`;
    const education = details.education && typeof details.education === 'object'
      ? details.education
      : {};
    const valueText = value => Array.isArray(value)
      ? value.filter(Boolean).join(', ')
      : String(value || '').trim();

    const rows = [
      ['Experience on listing', valueText(details.listing_experience)],
      ['Role', valueText(details.role)],
      ['Industry Type', valueText(details.industry_type)],
      ['Department', valueText(details.department)],
      ['Employment Type', valueText(details.employment_type)],
      ['Role Category', valueText(details.role_category)],
      ['UG Education', valueText(education.ug)],
      ['PG Education', valueText(education.pg)],
      ['Other Education', valueText(education.ppg)],
    ].filter(([, value]) => value);

    const skills = Array.isArray(details.key_skills)
      ? [...new Set(details.key_skills.map(valueText).filter(Boolean))]
      : [];

    metaContainer.innerHTML = rows.map(([label, value]) =>
      '<div class="source-detail-row"><span class="source-detail-label">' +
      esc(label) + '</span><span class="source-detail-value">' +
      esc(value) + '</span></div>'
    ).join('');

    skillsContainer.innerHTML = skills.map(skill =>
      '<span class="signal-pill signal-skill">' + esc(skill) + '</span>'
    ).join('');

    section.classList.toggle('is-hidden', rows.length === 0 && skills.length === 0);
    const skillsHeading = $('inspSourceKeySkillsHeading');
    if (skillsHeading) {
      skillsHeading.textContent = details.key_skills_from_description ? 'Skills mentioned in the JD' : 'Key Skills';
      skillsHeading.classList.toggle('is-hidden', skills.length === 0);
    }
  }

  function closeJobInspector() {
    state.selectedJobId = null;
    const pane = $('jobInspector');
    if (pane) pane.classList.add('is-hidden');
    document.querySelectorAll('.opportunity-row').forEach(row => row.classList.remove('is-selected'));
    if (history.state?.route?.startsWith('job/')) {
      setPortalRoute('jobs');
    }
  }

  function updateInspectorAppliedButton(job) {
    const markBtn = $('inspMarkAppliedBtn');
    const label = $('inspAppliedBtnLabel');
    if (!markBtn || !label) return;

    const applied = isJobApplied(job.id);
    markBtn.className = `btn-action-secondary ${applied ? 'is-applied' : ''}`;
    label.textContent = applied ? 'Applied (Click to Remove)' : 'Mark Applied';
    markBtn.onclick = () => toggleMarkJobApplied(job);
  }

  // =========================================================================
  // 11. Applied Jobs View Controller
  // =========================================================================
  function renderAppliedTable() {
    renderAppliedStats();
    const tbody = $('appliedTableBody');
    if (!tbody) return;

    if (state.appliedJobs.length === 0) {
      tbody.innerHTML = `
        <tr>
          <td colspan="6">
            <div style="text-align:center;padding:48px 24px;color:var(--text-muted);display:flex;flex-direction:column;align-items:center;gap:12px;">
              ${SVG_ICONS.checkCircle}
              <h3 style="font-size:14px;color:var(--text-primary);font-weight:600;">No applied opportunities recorded</h3>
              <p style="font-size:12.5px;color:var(--text-muted);max-width:320px;">Click "Mark Applied" on any opportunity in the feed to track your submissions here.</p>
              <button type="button" class="btn-action-primary" data-go-jobs-feed>Go to Jobs Feed</button>
            </div>
          </td>
        </tr>`;
      tbody.querySelector('[data-go-jobs-feed]')?.addEventListener('click', () => {
        window.showSection('jobsSection');
      });
      return;
    }

    tbody.innerHTML = state.appliedJobs.map(item => `
      <tr data-applied-id="${esc(item.id)}">
        <td>
          <a href="${esc(item.url)}" target="_blank" rel="noopener" style="font-weight:600;color:var(--text-primary);display:block;">${esc(item.title)}</a>
          <span style="font-size:12px;color:var(--text-muted);">${esc(item.company)}</span>
        </td>
        <td><span class="signal-pill">${esc(item.source || 'direct')}</span></td>
        <td class="meta-mono" style="font-size:12px;">${esc(fmtTimestamp(item.applied_at, 'minute'))}</td>
        <td>
          <div id="statusMount_${esc(item.id)}" style="min-width:140px;"></div>
        </td>
        <td>
          <input type="text" class="inline-notes-field" maxlength="2000" placeholder="Add notes…" value="${esc(item.notes || '')}" data-id="${esc(item.id)}">
        </td>
        <td>
          <div style="display:flex;gap:6px;">
            <a href="${esc(item.url)}" target="_blank" rel="noopener" class="btn-action-secondary" title="View original posting">
              ${SVG_ICONS.arrowUpRight}
            </a>
            <button type="button" class="btn-action-secondary btn-delete-applied" data-id="${esc(item.id)}" title="Delete record" style="color:var(--status-error) !important;">
              ${SVG_ICONS.trash}
            </button>
          </div>
        </td>
      </tr>
    `).join('');

    state.appliedJobs.forEach(item => {
      const mount = $(`statusMount_${item.id}`);
      if (mount) {
        new CustomDropdown({
          container: mount,
          id: `status_${item.id}`,
          ariaLabel: 'Application Status',
          options: [
            { value: 'Applied', label: 'Applied' },
            { value: 'Interviewing', label: 'Interviewing' },
            { value: 'Offer', label: 'Offer' },
            { value: 'Rejected', label: 'Rejected' },
          ],
          value: item.status || 'Applied',
          onChange: (val) => updateAppliedJobStatus(item.id, val),
        });
      }
    });

    tbody.querySelectorAll('.inline-notes-field').forEach(inp => {
      inp.addEventListener('change', e => updateAppliedJobNotes(e.target.dataset.id, e.target.value));
    });

    tbody.querySelectorAll('.btn-delete-applied').forEach(btn => {
      btn.addEventListener('click', e => {
        const id = e.currentTarget.dataset.id;
        if (confirm('Remove this opportunity from Applied tracking?')) {
          removeAppliedJob(id);
        }
      });
    });
  }

  function renderAppliedStats() {
    const total = state.appliedJobs.length;
    const interviewing = state.appliedJobs.filter(x => x.status === 'Interviewing').length;
    const offers = state.appliedJobs.filter(x => x.status === 'Offer').length;
    const rejected = state.appliedJobs.filter(x => x.status === 'Rejected').length;

    if ($('appliedStatTotal')) $('appliedStatTotal').textContent = total;
    if ($('appliedStatInterviewing')) $('appliedStatInterviewing').textContent = interviewing;
    if ($('appliedStatOffers')) $('appliedStatOffers').textContent = offers;
    if ($('appliedStatRejected')) $('appliedStatRejected').textContent = rejected;
  }

  function exportAppliedData(format) {
    if (state.appliedJobs.length === 0) {
      showToast('No applied jobs to export', 'info');
      return;
    }

    if (format === 'json') {
      const blob = new Blob([JSON.stringify(state.appliedJobs, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `job_beeper_applied_${new Date().toISOString().slice(0, 10)}.json`;
      a.click();
      URL.revokeObjectURL(url);
    } else {
      const headers = ['Application ID', 'Job ID', 'Job Title', 'Company', 'Source', 'Score', 'Status', 'Date Applied', 'URL', 'Notes'];
      const rows = state.appliedJobs.map(j => [
        `"${j.id}"`,
        `"${j.job_id}"`,
        `"${(j.title || '').replace(/"/g, '""')}"`,
        `"${(j.company || '').replace(/"/g, '""')}"`,
        `"${j.source || ''}"`,
        `"${j.score || 0}"`,
        `"${j.status || 'Applied'}"`,
        `"${j.applied_at || ''}"`,
        `"${j.url || ''}"`,
        `"${(j.notes || '').replace(/"/g, '""')}"`,
      ]);
      const csvContent = [headers.join(','), ...rows.map(r => r.join(','))].join('\n');
      const blob = new Blob([csvContent], { type: 'text/csv' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `job_beeper_applied_${new Date().toISOString().slice(0, 10)}.csv`;
      a.click();
      URL.revokeObjectURL(url);
    }
    showToast(`Exported ${state.appliedJobs.length} applied records`, 'success');
  }

  // =========================================================================
  // 12. Source Health Matrix Controller
  // =========================================================================
  const sourceLabels = {
    linkedin: 'LinkedIn', naukri: 'Naukri', instahyre: 'Instahyre',
    greenhouse: 'Greenhouse', ashby: 'Ashby', lever: 'Lever', workday: 'Workday',
    smartrecruiters: 'SmartRecruiters', workable: 'Workable', keka: 'Keka',
    darwinbox: 'Darwinbox', recruitee: 'Recruitee', hirebase: 'Hirebase',
    teamtailor: 'Teamtailor', breezy: 'Breezy HR', bamboohr: 'BambooHR',
    jobvite: 'Jobvite', hireology: 'Hireology',
    rippling: 'Rippling ATS', oraclecloud: 'Oracle Cloud Recruiting', avature: 'Avature',
    ycombinator: 'Y Combinator', icims: 'iCIMS',
    freshteam: 'Freshteam', cutshort: 'Cutshort', platsbanken: 'Platsbanken',
    weworkremotely: 'We Work Remotely', jobicy: 'Jobicy',
    remoteok: 'Remote OK', himalayas: 'Himalayas',
    hrsmart: 'HRsmart', ukg: 'UKG Pro / UltiPro', phenom: 'Phenom People', zoho: 'Zoho Recruit',
    taleo: 'Oracle Taleo', successfactors: 'SAP SuccessFactors', peoplestrong: 'PeopleStrong',
    eightfold: 'Eightfold AI', jibe: 'Jibe (iCIMS)',
  };

  function describeSourceStatus(source) {
    const runtime = source.runtime || {};
    const outcome = source.last_run_outcome || runtime.last_run_outcome;
    if (Date.parse(runtime.rate_limited_until) > Date.now() || outcome === 'rate_limited' || outcome === 'partial_rate_limited') {
      return { rank: 0, label: 'Rate limited', detail: 'The provider asked us to slow down.' };
    }
    if (source.source === 'naukri' && source.last_feed?.fresh === false) {
      return { rank: 0, label: 'Feed is stale', detail: 'Waiting for a fresh snapshot from the relay.' };
    }
    if (outcome === 'partial_failed') {
      return { rank: 0, label: 'Partial results', detail: 'Some boards or pages could not be fetched.' };
    }
    if (outcome === 'failed' || runtime.error || source.last_error) {
      return { rank: 0, label: 'Fetch failed', detail: 'Open Technical diagnostics for the error.' };
    }
    if (runtime.running) return { rank: 1, label: 'Fetching now' };
    if (!source.last_run) return { rank: 1, label: 'Waiting for first check' };
    return { rank: 2, label: 'Healthy' };
  }

  function sourceHealthToggle(enabled, label, name) {
    return `<form><button type="submit" name="enabled" value="${!enabled}"
      class="btn-pill btn-pill-secondary" aria-label="${esc(`${label} ${name}`)}">${label}</button></form>`;
  }

  function renderSourceHealthBoard(board, platformEnabled) {
    const name = board.company_name || 'Unknown employer';
    const status = board.enabled === false ? 'Paused'
      : !platformEnabled ? 'Platform disabled'
        : Date.parse(board.lease_until) > Date.now() ? 'Fetching now'
          : board.last_outcome?.replaceAll('_', ' ') || 'Not run yet';
    const nextDue = board.is_active && board.enabled !== false && platformEnabled
      ? fmtTimestamp(board.next_due_at, 'minute') : '—';
    return `<li class="source-health-board" data-board-key="${esc(board.board_key)}">
      <strong>${esc(name)}</strong>
      <span class="signal-pill signal-neutral">${esc(status)}</span>
      <p class="auth-description">Next check (IST) ${esc(nextDue || '—')} ·
        ${esc(board.last_jobs_new ?? 0)} jobs added last run · ${esc(board.poll_interval_seconds ?? '—')}s base interval
        ${board.baseline_pending ? ' · Baseline pending' : ''}
        ${board.last_error_type ? ` · ${esc(board.last_error_type)}` : ''}</p>
      <div class="source-health-controls">
        ${typeof board.enabled === 'boolean'
          ? sourceHealthToggle(board.enabled, board.enabled ? 'Pause' : 'Resume', name) : ''}
        ${Object.hasOwn(board, 'poll_override_seconds') ? `<form class="source-health-controls">
          <label>Interval (seconds)
            <input class="number-field-input" name="poll_seconds" type="number" min="60" max="86400" step="1"
              value="${esc(board.poll_override_seconds ?? '')}" placeholder="Automatic"
              aria-label="${esc(`Polling interval in seconds for ${name}`)}">
          </label>
          <button type="submit" class="btn-pill btn-pill-secondary">Save interval</button>
        </form>` : ''}
      </div>
    </li>`;
  }

  function renderSourceHealth() {
    if (!state.isAdmin) return;
    const tree = $('sourceOverviewTable');
    const expanded = new Set([...tree.querySelectorAll('details[open]')].map(item => item.dataset.source));
    const scheduler = state.boardSchedulerStatus;
    const settings = scheduler?.source_enabled || {};
    const groups = new Map(state.sourceStatus.map(source => [source.source, { ...source, boards: [] }]));
    for (const source of Object.keys(settings)) {
      if (!groups.has(source)) groups.set(source, { source, boards: [] });
    }
    for (const board of scheduler?.configured_boards || []) {
      if (!groups.has(board.source)) groups.set(board.source, { source: board.source, boards: [] });
      groups.get(board.source).boards.push(board);
    }
    groups.delete('hirebase');
    const platforms = [...groups.values()].map(source => {
      const enabled = settings[source.source] ?? source.enabled ?? true;
      return {
        ...source, enabled,
        name: sourceLabels[source.source] || source.source,
        status: enabled ? describeSourceStatus(source) : { rank: 3, label: 'Disabled' },
      };
    }).sort((a, b) => a.status.rank - b.status.rank || a.name.localeCompare(b.name));
    const enabledCount = platforms.filter(source => source.enabled).length;
    const issues = platforms.filter(source => source.status.rank === 0).length;
    $('sourceOverviewStatus').textContent = state.sourceStatusError ? 'Source telemetry is unavailable. Try Refresh status.'
      : platforms.length ? `${enabledCount} enabled · ${issues} need attention` : 'Loading sources…';
    tree.innerHTML = platforms.map(source => `<details class="source-disclosure" data-source="${esc(source.source)}"
      ${expanded.has(source.source) ? 'open' : ''}>
      <summary>${esc(source.name)} <span>${esc(source.status.label)} ·
        ${Number(source.last_24h?.new_jobs || 0).toLocaleString('en-IN')} jobs added (24h)
        ${source.boards.length ? ` · ${source.boards.length} boards` : ''}</span></summary>
      <div class="source-disclosure-content">
        <p class="auth-description">Last check (IST) ${esc(source.last_run ? fmtTimestamp(source.last_run, 'minute') : '—')}
          ${source.status.detail ? ` · ${esc(source.status.detail)}` : ''}</p>
        ${typeof settings[source.source] === 'boolean'
          ? sourceHealthToggle(source.enabled, source.enabled ? 'Disable platform' : 'Enable platform', source.name) : ''}
        ${source.boards.length ? `<ul class="source-health-boards">${source.boards
          .sort((a, b) => (a.company_name || '').localeCompare(b.company_name || ''))
          .map(board => renderSourceHealthBoard(board, source.enabled)).join('')}</ul>`
          : `<p class="auth-description">${scheduler ? 'No scheduled company boards.' : 'Company schedules are unavailable.'}</p>`}
      </div>
    </details>`).join('');
    if ($('sourceDiagnostics').open) renderSourceDiagnostics();
  }

  let sourceHealthSaving = false;

  async function saveSourceHealthSetting(event) {
    event.preventDefault();
    const form = event.target;
    const button = event.submitter;
    if (!state.isAdmin || sourceHealthSaving || !button) return;
    const { source } = form.closest('[data-source]').dataset;
    const boardKey = form.closest('[data-board-key]')?.dataset.boardKey;
    const payload = { source };
    if (boardKey) payload.board_key = boardKey;
    if (button.name === 'enabled') payload.enabled = button.value === 'true';
    else {
      const value = form.elements.poll_seconds.value;
      payload.poll_seconds = value === '' ? null : Number(value);
    }
    sourceHealthSaving = true;
    button.disabled = true;
    try {
      const response = await authClient.request('/discovery/scheduler/settings', { method: 'PATCH', body: payload });
      if (response.status === 401) { window.location.reload(); return; }
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(authClient.formatErrorDetail(data.detail) || `Save failed (HTTP ${response.status}).`);
      }
      if (!boardKey && state.config) {
        (state.config.source_enabled ??= {})[source] = payload.enabled;
        const input = [...document.querySelectorAll('#cfgSourcesWrap input[data-source]')]
          .find(item => item.dataset.source === source);
        if (input) input.checked = payload.enabled;
      }
      if (boardKey && state.config) {
        const key = `${source}/${boardKey}`;
        if (Object.hasOwn(payload, 'enabled')) {
          const paused = new Set(state.config.paused_boards || []);
          if (payload.enabled) paused.delete(key);
          else paused.add(key);
          state.config.paused_boards = [...paused];
        } else {
          const intervals = state.config.poll_seconds ??= {};
          if (payload.poll_seconds === null) delete intervals[key];
          else intervals[key] = payload.poll_seconds;
        }
      }
      state.boardSchedulerStatus = await response.json();
      renderBoardSchedulerStatus();
      renderSourceHealth();
      const platform = [...$('sourceOverviewTable').children].find(item => item.dataset.source === source);
      const board = boardKey && [...(platform?.querySelectorAll('[data-board-key]') || [])]
        .find(item => item.dataset.boardKey === boardKey);
      (board || platform)?.querySelector(button.name === 'enabled' ? 'button[name="enabled"]' : 'input[name="poll_seconds"]')?.focus();
      showToast('Source setting saved.', 'success');
    } catch (error) {
      showToast(error.message || 'Could not save source setting.', 'error', 7000);
    } finally {
      button.disabled = false;
      sourceHealthSaving = false;
    }
  }

  function renderSourceDiagnostics() {
    const tbody = $('sourceHealthTableBody');
    if (!tbody) return;

    if (state.sourceStatus.length === 0) {
      tbody.innerHTML = `<tr><td colspan="12" style="text-align:center;color:var(--text-muted);padding:var(--space-20);">${state.sourceStatusError ? 'Source telemetry is unavailable.' : 'Loading source telemetry…'}</td></tr>`;
      return;
    }

    tbody.innerHTML = state.sourceStatus.map(src => {
      const runtime = src.runtime || {};
      const metrics24h = src.last_24h || {};
      const measuredRuns = Number(metrics24h.measured_runs || 0);
      const totalRuns = Number(metrics24h.runs || 0);
      const metricsMeasured = measuredRuns > 0;
      const runCoverage = metricsMeasured
        ? `${measuredRuns} / ${totalRuns}`
        : '<span style="color:var(--text-muted);">Not measured</span>';
      const metricValue = value => metricsMeasured ? esc(value ?? 0) : '<span style="color:var(--text-muted);">Not measured</span>';
      const pageBoardFailures = metricsMeasured
        ? `${Number(metrics24h.pages_failed || 0)}/${Number(metrics24h.pages_attempted || 0)} pages · ${Number(metrics24h.boards_failed || 0)}/${Number(metrics24h.boards_attempted || 0)} boards`
        : '<span style="color:var(--text-muted);">Not measured</span>';
      const errorText = runtime.error || src.last_error || '';
      const relayFeed = src.source === 'naukri' ? src.last_feed : null;
      const relayFeedNote = relayFeed
        ? '<div style="color:' + (relayFeed.fresh ? 'var(--text-muted)' : 'var(--status-warning)') + ';font-size:11px;margin-bottom:4px;">Last good relay: ' + Math.floor(Number(relayFeed.age_seconds || 0) / 60) + 'm old · ' + esc(relayFeed.jobs_count ?? 0) + ' jobs · ' + (relayFeed.fresh ? 'fresh' : 'STALE') + ' · ' + (relayFeed.snapshot_unchanged ? 'same snapshot' : 'updated snapshot') + '</div>'
        : '';
      const runOutcome = src.last_run_outcome || runtime.last_run_outcome || '';
      const isPartial = runOutcome === 'partial_failed' || runOutcome === 'partial_rate_limited';
      const isError = Boolean(errorText) && !isPartial;
      const isRunning = Boolean(runtime.running);
      const isDisabled = src.enabled === false;
      const sourceLabels = {
        linkedin: 'LinkedIn',
        naukri: 'Naukri (Relay)',
        instahyre: 'Instahyre',
        greenhouse: 'Greenhouse',
        ashby: 'Ashby',
        lever: 'Lever',
        workday: 'Workday',
        smartrecruiters: 'SmartRecruiters',
        workable: 'Workable',
        keka: 'Keka',
        darwinbox: 'Darwinbox',
        hirebase: 'Hirebase (budgeted index)',
        theirstack: 'TheirStack (webhook)',
        theirstack_api: 'TheirStack API (budgeted polling)',
        remoteok: 'Remote OK',
        himalayas: 'Himalayas',
        weworkremotely: 'We Work Remotely',
        jobicy: 'Jobicy',
      };
      const sourceName = sourceLabels[src.source] || src.source;
      let statusBadge = `<span class="signal-pill signal-success">${SVG_ICONS.check} ACTIVE</span>`;
      if (isDisabled) {
        statusBadge = `<span class="signal-pill" style="background:var(--surface-muted);color:var(--text-muted);border-color:var(--border-default);">DISABLED</span>`;
      } else if (isRunning) {
        statusBadge = `<span class="signal-pill signal-warning">${SVG_ICONS.rotateCw} RUNNING</span>`;
      } else if (isPartial) {
        statusBadge = `<span class="signal-pill signal-warning">PARTIAL</span>`;
      } else if (isError) {
        statusBadge = `<span class="signal-pill" style="background:var(--status-error-subtle);color:var(--status-error);border-color:var(--status-error-border);">${SVG_ICONS.x} ERROR</span>`;
      }

      return `
        <tr>
          <td><b style="color:var(--text-primary);">${esc(sourceName)}</b></td>
          <td>${statusBadge}</td>
          <td class="meta-mono">${esc(src.jobs_seen ?? 0)}</td>
          <td class="meta-mono">${esc(src.new_jobs ?? 0)}</td>
          <td class="meta-mono">${runCoverage}</td>
          <td class="meta-mono">${metricValue(metrics24h.requests_attempted)}</td>
          <td class="meta-mono">${metricValue(metrics24h.http_429)}</td>
          <td class="meta-mono">${metricValue(metrics24h.retry_attempts)}</td>
          <td class="meta-mono">${metricsMeasured ? `${esc(metrics24h.avg_request_duration_ms ?? '—')} ms` : '<span style="color:var(--text-muted);">Not measured</span>'}</td>
          <td class="meta-mono">${pageBoardFailures}</td>
          <td class="meta-mono" style="font-size:12px;">${esc(fmtTimestamp(runtime.last_success, 'minute'))}</td>
          <td>
            ${relayFeedNote}
            ${errorText ? `<code style="color:${isPartial ? 'var(--status-warning)' : 'var(--status-error)'};font-family:var(--font-mono);font-size:11px;">${esc(errorText)}</code>` : '<span style="color:var(--text-muted);font-size:12px;">Operational</span>'}
          </td>
        </tr>
      `;
    }).join('');
  }

  function renderBoardSchedulerStatus() {
    const summary = $('boardSchedulerSummary');
    const tbody = $('boardSchedulerTableBody');
    const hostBody = $('boardSchedulerHostTableBody');
    if (!summary || !tbody || !hostBody) return;
    const data = state.boardSchedulerStatus;
    if (!data) {
      summary.textContent = 'Persistent board scheduler status is not available yet.';
      tbody.innerHTML = '<tr><td colspan="10" style="text-align:center;color:var(--text-muted);padding:var(--space-10);">No scheduler data.</td></tr>';
      hostBody.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:var(--space-8);">No host budget data.</td></tr>';
      return;
    }
    const boards = Array.isArray(data.boards) ? data.boards : [];
    const hosts = Array.isArray(data.hosts) ? data.hosts : [];
    const active = Number(data.active_boards || 0);
    const inactive = Number(data.inactive_boards || 0);
    summary.textContent = `${active} active employer boards · ${inactive} inactive history records · up to ${Number(data.max_concurrent_hosts || 0)} concurrent API hosts · one active board per host · ${Number(data.host_min_interval_seconds || 0)}s minimum host spacing. ${boards.length ? 'All due times and outcomes are persisted in SQLite.' : 'No explicitly configured ATS employer boards are currently scheduled.'}`;

    tbody.innerHTML = boards.length ? boards.map(board => {
      const isActive = Boolean(board.is_active);
      const leased = Boolean(board.lease_until);
      const outcome = board.last_outcome || 'Not run yet';
      const outcomeClass = ['success'].includes(outcome) ? 'signal-success'
        : ['rate_limited', 'partial_rate_limited', 'partial_failed'].includes(outcome) ? 'signal-warning'
          : ['failed'].includes(outcome) ? 'signal-warning' : '';
      const result = leased
        ? `<span class="signal-pill signal-warning">RUNNING</span><div class="auth-description">Lease until ${esc(fmtTimestamp(board.lease_until, 'minute'))}</div>`
        : `<span class="signal-pill ${outcomeClass}">${esc(outcome.toUpperCase())}</span>`;
      const due = isActive ? fmtTimestamp(board.next_due_at, 'minute') : 'Inactive';
      const baseline = board.baseline_pending
        ? '<span class="signal-pill signal-warning">PENDING</span>'
        : '<span class="signal-pill signal-success">CLEAR</span>';
      return `<tr>
        <td><b>${esc(sourceLabels[board.source] || board.source)}</b></td>
        <td>${esc(board.company_name || 'Unknown employer')}</td>
        <td class="meta-mono">${esc(board.board_key)}</td>
        <td class="meta-mono">${esc(board.host_key)}</td>
        <td class="meta-mono">${esc(board.poll_interval_seconds)}s</td>
        <td class="meta-mono">${esc(due || '—')}</td>
        <td>${result}${board.last_error_type ? `<div class="auth-description">${esc(board.last_error_type)}</div>` : ''}</td>
        <td class="meta-mono">${esc(board.last_jobs_seen ?? 0)} / ${esc(board.last_jobs_new ?? 0)}</td>
        <td class="meta-mono">${esc(board.consecutive_failures ?? 0)}</td>
        <td>${baseline}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="10" style="text-align:center;color:var(--text-muted);padding:var(--space-10);">No enabled, explicitly configured ATS employer boards.</td></tr>';

    hostBody.innerHTML = hosts.length ? hosts.map(host => {
      const leased = Boolean(host.lease_until);
      const cooldown = host.cooldown_until && Date.parse(host.cooldown_until) > Date.now();
      const leaseLabel = leased ? `${esc(host.lease_source || '')} · ${esc(host.lease_board_key || '')}` : 'Idle';
      const result = host.last_outcome ? esc(host.last_outcome.toUpperCase()) : 'Not run yet';
      return `<tr>
        <td class="meta-mono">${esc(host.host_key)}</td>
        <td>${leased ? '<span class="signal-pill signal-warning">IN USE</span>' : 'Idle'}<div class="auth-description">${leaseLabel}</div></td>
        <td class="meta-mono">${esc(fmtTimestamp(host.next_allowed_at, 'minute') || 'Now')}</td>
        <td class="meta-mono">${cooldown ? `<span class="signal-pill signal-warning">${esc(fmtTimestamp(host.cooldown_until, 'minute'))}</span>` : 'None active'}</td>
        <td class="meta-mono">${esc(host.http_429_count ?? 0)}</td>
        <td>${result}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:var(--space-8);">No API-host budgets have been recorded.</td></tr>';
  }

  async function loadBoardSchedulerStatus() {
    if (!state.isAdmin) return;
    try {
      const response = await authClient.request('/discovery/scheduler/status', { cache: 'no-store' });
      if (response.status === 401) { window.location.reload(); return; }
      if (!response.ok) throw new Error(`Persistent scheduler status unavailable (HTTP ${response.status}).`);
      state.boardSchedulerStatus = await response.json();
    } catch {
      state.boardSchedulerStatus = null;
    }
    renderBoardSchedulerStatus();
  }

  // =========================================================================
  // 13. Configuration & Preferences Management
  // =========================================================================
  const PROFILE_WORK_MODES = ['On-site', 'Hybrid', 'Remote'];
  const PROFILE_ANYWHERE = 'Anywhere in the World';
  const PROFILE_MODE_LOCATION_INPUTS = {
    'On-site': ['onsiteLocationsTagContainer', 'onsiteLocationsInput'],
    Hybrid: ['hybridLocationsTagContainer', 'hybridLocationsInput'],
    Remote: ['remoteLocationsTagContainer', 'remoteLocationsInput'],
  };
  let hybridLocationSyncing = false;
  let hybridExcludedOnsiteLocations = [];

  function normalizedModeLocations(config) {
    const stored = config?.work_mode_locations;
    if (stored && typeof stored === 'object' && !Array.isArray(stored) && Object.keys(stored).length) {
      return Object.fromEntries(PROFILE_WORK_MODES.map(mode => [mode, Array.isArray(stored[mode]) ? stored[mode] : []]));
    }
    const legacy = Array.isArray(config?.locations) ? config.locations : [];
    return Object.fromEntries(PROFILE_WORK_MODES.map(mode => [
      mode,
      mode === 'Remote' && config?.remote_worldwide ? [PROFILE_ANYWHERE] : [...legacy],
    ]));
  }

  function updatePreferencesModeScopes() {
    let onsiteSelected = false;
    document.querySelectorAll('input[name="preferredWorkMode"]').forEach(input => {
      if (input.value === 'On-site') onsiteSelected = input.checked;
      const scope = document.querySelector(`[data-preference-mode-scope="${CSS.escape(input.value)}"]`);
      const panel = scope?.querySelector(`[data-preference-mode-location="${CSS.escape(input.value)}"]`);
      if (panel) panel.hidden = !input.checked;
      const error = document.querySelector(`[data-mode-location-error="${CSS.escape(input.value)}"]`);
      if (!input.checked && error) error.hidden = true;
    });
    const hybridCopy = $('hybridSameAsOnsiteLocations');
    const hybridCopyLabel = hybridCopy?.closest('.preferences-mode-copy');
    const hybridEnabled = Boolean(document.querySelector('input[name="preferredWorkMode"][value="Hybrid"]')?.checked);
    if (hybridCopy && (!onsiteSelected || !hybridEnabled)) {
      hybridCopy.checked = false;
      hybridExcludedOnsiteLocations = [];
    }
    if (hybridCopyLabel) hybridCopyLabel.hidden = !onsiteSelected || !hybridEnabled;
    updateHybridLocationCopyState();
  }

  function syncHybridLocationsFromOnsite() {
    if (!$('hybridSameAsOnsiteLocations')?.checked) return;
    const onsite = tagInputs.onsiteLocationsTagContainer?.getTags() || [];
    const onsiteKeys = new Set(onsite.map(preferenceLocationKey));
    hybridExcludedOnsiteLocations = hybridExcludedOnsiteLocations.filter(value => onsiteKeys.has(preferenceLocationKey(value)));
    const excluded = new Set(hybridExcludedOnsiteLocations.map(preferenceLocationKey));
    const inherited = onsite.filter(value => !excluded.has(preferenceLocationKey(value)));
    const currentHybrid = tagInputs.hybridLocationsTagContainer?.getTags() || [];
    const hybrid = mergePreferenceLocations(currentHybrid, inherited);
    hybridLocationSyncing = true;
    try { tagInputs.hybridLocationsTagContainer?.setTags(hybrid); }
    finally { hybridLocationSyncing = false; }
    if (!preferenceLocationsOverlap(onsite, hybrid)) {
      const control = $('hybridSameAsOnsiteLocations');
      if (control) control.checked = false;
      hybridExcludedOnsiteLocations = [];
    }
  }

  function updateHybridLocationCopyState() {
    const container = $('hybridLocationsTagContainer');
    const input = $('hybridLocationsInput');
    if (container) {
      container.classList.remove('is-copy-locked');
      container.removeAttribute('aria-disabled');
    }
    if (input) input.disabled = false;
    document.querySelectorAll('[data-location-worldwide="Hybrid"]').forEach(button => { button.disabled = false; });
  }

  function preferenceLocationKey(value) {
    return String(value || '').normalize('NFKC').trim().toLocaleLowerCase();
  }

  function preferenceLocationsOverlap(first, second) {
    if (second.some(value => preferenceLocationKey(value) === PROFILE_ANYWHERE.toLocaleLowerCase())) return first.length > 0;
    const values = new Set(second.map(preferenceLocationKey));
    return first.some(value => values.has(preferenceLocationKey(value)));
  }

  function mergePreferenceLocations(existing, incoming) {
    const values = [...existing, ...incoming];
    if (values.some(value => preferenceLocationKey(value) === PROFILE_ANYWHERE.toLocaleLowerCase())) return [PROFILE_ANYWHERE];
    const seen = new Set();
    return values.filter(value => {
      const key = preferenceLocationKey(value);
      if (!key || seen.has(key)) return false;
      seen.add(key);
      return true;
    });
  }

  function removeOnsiteLocationsFromHybrid(onsiteValues) {
    const onsiteKeys = new Set((onsiteValues || []).map(preferenceLocationKey));
    if (!onsiteKeys.size) return;
    const hybrid = tagInputs.hybridLocationsTagContainer?.getTags() || [];
    hybridLocationSyncing = true;
    try {
      tagInputs.hybridLocationsTagContainer?.setTags(hybrid.filter(value => !onsiteKeys.has(preferenceLocationKey(value))));
    } finally {
      hybridLocationSyncing = false;
    }
  }

  function updateHybridLocationInheritanceFromHybrid() {
    if (hybridLocationSyncing || !$('hybridSameAsOnsiteLocations')?.checked) return;
    const onsite = tagInputs.onsiteLocationsTagContainer?.getTags() || [];
    const hybrid = tagInputs.hybridLocationsTagContainer?.getTags() || [];
    const hybridKeys = new Set(hybrid.map(preferenceLocationKey));
    hybridExcludedOnsiteLocations = onsite.filter(value => !hybridKeys.has(preferenceLocationKey(value)));
    if (!preferenceLocationsOverlap(onsite, hybrid)) {
      const control = $('hybridSameAsOnsiteLocations');
      if (control) control.checked = false;
      hybridExcludedOnsiteLocations = [];
    }
    updateHybridLocationCopyState();
  }

  function populatePreferencesForm() {
    if (!state.config) return;
    const c = state.config;

    tagInputs.rolesTagContainer?.setTags(c.target_roles || []);
    tagInputs.locationsTagContainer?.setTags(c.locations || []);
    tagInputs.skillsTagContainer?.setTags(c.skills || []);
    tagInputs.excludeTitlesTagContainer?.setTags(c.title_exclude || []);
    tagInputs.excludeRolesTagContainer?.setTags(c.excluded_role_terms || []);
    if ($('skillsMustMatchToggle')) $('skillsMustMatchToggle').checked = Boolean(c.skills_must_match);
    if ($('remoteWorldwideToggle')) $('remoteWorldwideToggle').checked = Boolean(c.remote_worldwide);

    const modeLocations = normalizedModeLocations(c);
    document.querySelectorAll('input[name="preferredWorkMode"]').forEach(input => {
      input.checked = Array.isArray(c.work_modes) && c.work_modes.includes(input.value);
    });
    for (const [mode, [containerId]] of Object.entries(PROFILE_MODE_LOCATION_INPUTS)) {
      tagInputs[containerId]?.setTags(modeLocations[mode]);
    }
    if ($('hybridSameAsOnsiteLocations')) $('hybridSameAsOnsiteLocations').checked = Boolean(c.hybrid_includes_onsite_locations);
    hybridExcludedOnsiteLocations = Array.isArray(c.hybrid_excluded_onsite_locations) ? [...c.hybrid_excluded_onsite_locations] : [];
    updatePreferencesModeScopes();
    syncHybridLocationsFromOnsite();
    updateHybridLocationCopyState();

    if ($('cfgCandidateExp')) $('cfgCandidateExp').value = c.candidate_experience_years ?? '';
    if ($('cfgMinExp')) $('cfgMinExp').value = c.min_experience_years ?? '';
    if ($('cfgMaxExp')) $('cfgMaxExp').value = c.max_experience_years ?? 3;
    if ($('cfgMatchThreshold')) $('cfgMatchThreshold').value = c.match_threshold ?? 55;
    if ($('cfgMaxAge')) $('cfgMaxAge').value = c.max_age_hours ?? 72;

    if ($('cfgRemoteOnly')) $('cfgRemoteOnly').checked = Boolean(c.remote_only);
    if ($('cfgRequireExp')) $('cfgRequireExp').checked = Boolean(c.require_explicit_experience_for_alerts);
    if ($('cfgTelegramAlerts')) $('cfgTelegramAlerts').checked = c.notifications_enabled !== false;

    const enabled = c.source_enabled || {};
    document.querySelectorAll('#cfgSourcesWrap input[data-source]').forEach(input => {
      const src = input.dataset.source;
      input.checked = enabled[src] === true;
    });
    const workdayBoards = $('cfgWorkdayBoards');
    if (workdayBoards) workdayBoards.value = JSON.stringify(c.workday_boards || [], null, 2);
    const smartRecruitersBoards = $('cfgSmartRecruitersBoards');
    if (smartRecruitersBoards) smartRecruitersBoards.value = JSON.stringify(c.smartrecruiters_boards || [], null, 2);
    const workableBoards = $('cfgWorkableBoards');
    if (workableBoards) workableBoards.value = JSON.stringify(c.workable_boards || [], null, 2);
    const kekaBoards = $('cfgKekaBoards');
    if (kekaBoards) kekaBoards.value = JSON.stringify(c.keka_boards || [], null, 2);
    const darwinboxBoards = $('cfgDarwinboxBoards');
    if (darwinboxBoards) darwinboxBoards.value = JSON.stringify(c.darwinbox_boards || [], null, 2);
    const eightfoldBoards = $('cfgEightfoldBoards');
    if (eightfoldBoards) eightfoldBoards.value = JSON.stringify(c.eightfold_boards || [], null, 2);

  }

  function collectPreferencesPayload() {
    const next = JSON.parse(JSON.stringify(state.config || {}));

    next.target_roles = tagInputs.rolesTagContainer?.getTags() || [];
    next.locations = tagInputs.locationsTagContainer?.getTags() || [];
    next.skills = tagInputs.skillsTagContainer?.getTags() || [];
    next.title_exclude = tagInputs.excludeTitlesTagContainer?.getTags() || [];
    next.excluded_role_terms = tagInputs.excludeRolesTagContainer?.getTags() || [];

    const cand = $('cfgCandidateExp')?.value.trim();
    const min = $('cfgMinExp')?.value.trim();

    next.candidate_experience_years = cand === '' ? null : Number(cand);
    next.min_experience_years = min === '' ? null : Number(min);
    next.max_experience_years = Number($('cfgMaxExp')?.value || (state.isAdmin ? 3 : 30));
    next.match_threshold = Number($('cfgMatchThreshold')?.value || 55);
    next.max_age_hours = Number($('cfgMaxAge')?.value || 72);

    next.remote_only = Boolean($('cfgRemoteOnly')?.checked);
    next.require_explicit_experience_for_alerts = Boolean($('cfgRequireExp')?.checked);
    next.notifications_enabled = Boolean($('cfgTelegramAlerts')?.checked);

    next.source_enabled = {};
    document.querySelectorAll('#cfgSourcesWrap input[data-source]').forEach(input => {
      next.source_enabled[input.dataset.source] = input.checked;
    });
    const boardArrays = [
      ['cfgWorkdayBoards', 'workday_boards', 'Workday'],
      ['cfgSmartRecruitersBoards', 'smartrecruiters_boards', 'SmartRecruiters'],
      ['cfgWorkableBoards', 'workable_boards', 'Workable'],
      ['cfgKekaBoards', 'keka_boards', 'Keka'],
      ['cfgDarwinboxBoards', 'darwinbox_boards', 'Darwinbox'],
      ['cfgEightfoldBoards', 'eightfold_boards', 'Eightfold'],
    ];
    for (const [elementId, configKey, label] of boardArrays) {
      const raw = $(elementId)?.value.trim() || '[]';
      try {
        next[configKey] = JSON.parse(raw);
      } catch {
        throw new Error(`${label} board configuration must be valid JSON.`);
      }
      if (!Array.isArray(next[configKey])) {
        throw new Error(`${label} board configuration must be a JSON array.`);
      }
    }

    return next;
  }

  function collectUserPreferencesPayload() {
    const payload = collectPreferencesPayload();
    const workModes = [...document.querySelectorAll('input[name="preferredWorkMode"]:checked')].map(input => input.value);
    const workModeLocations = Object.fromEntries(Object.entries(PROFILE_MODE_LOCATION_INPUTS).map(([mode, [containerId]]) => [
      mode,
      tagInputs[containerId]?.getTags() || [],
    ]));
    const locations = [...new Set(workModes.flatMap(mode => workModeLocations[mode] || [])
      .filter(location => String(location).trim().toLocaleLowerCase() !== PROFILE_ANYWHERE.toLocaleLowerCase()))];
    return {
      target_roles: payload.target_roles, locations, skills: payload.skills,
      skills_must_match: Boolean($('skillsMustMatchToggle')?.checked),
      remote_worldwide: workModes.includes('Remote') && workModeLocations.Remote.length === 1 && workModeLocations.Remote[0] === PROFILE_ANYWHERE,
      work_mode_locations: workModeLocations,
      hybrid_includes_onsite_locations: Boolean($('hybridSameAsOnsiteLocations')?.checked),
      hybrid_excluded_onsite_locations: [...hybridExcludedOnsiteLocations],
      title_exclude: payload.title_exclude, excluded_role_terms: payload.excluded_role_terms,
      candidate_experience_years: payload.candidate_experience_years,
      min_experience_years: payload.min_experience_years, max_experience_years: payload.max_experience_years,
      match_threshold: payload.match_threshold, max_age_hours: payload.max_age_hours,
      remote_only: workModes.length === 1 && workModes[0] === 'Remote',
      work_modes: workModes,
    };
  }

  async function loadTelegramStatus() {
    const panel = $('telegramConnectPanel');
    if (panel) panel.hidden = true;
    const status = $('telegramConnectionStatus');
    try {
      const response = await authClient.request('/telegram/status', { cache: 'no-store' });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || 'Could not load Telegram status.');
      if (panel) panel.hidden = false;
      const connected = Boolean(data.connection?.connected);
      if (status) status.textContent = connected
        ? 'Telegram is connected. Notifications are not enabled by this link.'
        : data.configured
          ? 'Telegram is not connected yet.'
          : 'Telegram linking is not configured by the administrator yet.';
      const createButton = $('createTelegramLinkBtn');
      if (createButton) createButton.hidden = !data.configured;
      const disconnectButton = $('disconnectTelegramBtn');
      if (disconnectButton) disconnectButton.hidden = !connected;
      const notificationToggle = $('telegramNotificationsEnabled');
      const notificationStatus = $('telegramNotificationSettingsStatus');
      try {
        const settingsResponse = await authClient.request('/notifications/settings', { cache: 'no-store' });
        const settingsData = await settingsResponse.json().catch(() => ({}));
        if (!settingsResponse.ok) throw new Error(settingsData.detail || 'Could not load notification settings.');
        if (notificationToggle) {
          notificationToggle.checked = Boolean(settingsData.settings?.enabled);
          notificationToggle.disabled = !connected;
        }
        if (notificationStatus) notificationStatus.textContent = settingsData.settings?.enabled
          ? `Job alerts are on. Only jobs discovered after ${new Date(settingsData.settings.enabled_at).toLocaleString()} are eligible.`
          : connected ? 'Job alerts are off. Turn them on to receive matching jobs discovered from that point forward.' : 'Connect Telegram before enabling alerts. Alerts are off by default.';
      } catch (settingsError) {
        if (notificationStatus) notificationStatus.textContent = settingsError.message || 'Could not load notification settings.';
      }
    } catch (error) {
      if (panel) panel.hidden = Boolean(state.isAdmin);
      if (!state.isAdmin && status) status.textContent = error.message || 'Could not load Telegram status.';
    }
  }

  const GOOGLE_ALERTS_GMAIL_DISCLOSURE_VERSION = '2026-11-22-v2';

  function formatGmailMessageCounts(counts = {}) {
    const entries = ['queued', 'processing', 'retry', 'processed', 'skipped', 'dead']
      .map(key => [key, Number(counts[key] || 0)])
      .filter(([, value]) => value > 0);
    return entries.length ? entries.map(([key, value]) => `${value} ${key}`).join(' · ') : 'No message counts yet';
  }

  function formatGmailDeliveryCounts(counts = {}) {
    const labels = [
      ['queued', 'queued'], ['sending', 'sending'], ['sent', 'sent'],
      ['failed', 'failed'], ['dead', 'dead'], ['cancelled', 'cancelled'],
    ];
    const entries = labels.map(([key, label]) => [label, Number(counts[key] || 0)])
      .filter(([, value]) => value > 0);
    return entries.length ? entries.map(([label, value]) => `${value} ${label}`).join(' · ') : 'No eligible historical alerts yet';
  }

  async function loadGoogleAlertsGmailStatus() {
    const panel = $('googleAlertsGmailPanel');
    if (!panel) return;
    panel.hidden = !state.isAdmin;
    if (!state.isAdmin) return;

    const status = $('googleAlertsGmailStatus');
    const syncProgress = $('googleAlertsGmailSyncProgress');
    const deliveryProgress = $('googleAlertsGmailDeliveryProgress');
    const connectButton = $('connectGoogleAlertsGmailBtn');
    const dataUseConsent = $('googleAlertsGmailDataUseConsent');
    const disconnectButton = $('disconnectGoogleAlertsGmailBtn');
    const pauseButton = $('pauseGoogleAlertsBackfillBtn');
    const resumeButton = $('resumeGoogleAlertsBackfillBtn');
    const retryButton = $('retryGoogleAlertsBackfillBtn');
    try {
      const response = await authClient.request('/integrations/google-alerts/gmail/status', { cache: 'no-store' });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || 'Could not load Gmail integration status.');

      const configured = Boolean(data.configured);
      const enabled = Boolean(data.enabled);
      const connected = Boolean(data.connected);
      if (status) {
        status.textContent = !configured
          ? 'Personal Gmail integration is not configured on the server yet.'
          : !enabled
            ? 'Personal Gmail integration is configured but disabled. The live-access and Google restricted-data policy gates must be cleared before connecting.'
            : connected
              ? 'Personal Gmail is connected. Only the dedicated Google Alerts label is processed; message bodies and alert search queries are not shown here.'
              : 'Ready to connect. Use the personal Gmail account that owns your Google Alerts and has the dedicated label/filter.';
      }
      if (connectButton) {
        connectButton.hidden = !configured || !enabled || connected;
        connectButton.disabled = !dataUseConsent || !dataUseConsent.checked;
      }
      if (disconnectButton) disconnectButton.hidden = !connected;

      const sync = data.sync || null;
      if (syncProgress) {
        if (!connected) {
          syncProgress.textContent = 'Sync will start after the Gmail connection is enabled.';
        } else if (!sync) {
          syncProgress.textContent = 'Connected. The initial label-scoped backfill has not started yet.';
        } else {
          const stageLabels = {
            scanning: 'Scanning historical messages',
            history_catchup: 'Catching up arrivals during the initial scan',
            draining: 'Processing verified historical results',
            complete: 'Initial backfill complete; incremental history reconciliation is active',
          };
          const updated = sync.updated_at ? ` · updated ${new Date(sync.updated_at).toLocaleString()}` : '';
          const lastError = sync.last_error_code ? ` · last sync error: ${sync.last_error_code}` : '';
          syncProgress.textContent = `${stageLabels[sync.backfill_state] || `Sync stage: ${sync.backfill_state || 'unknown'}`} · ${formatGmailMessageCounts(sync.message_counts)}${updated}${lastError}`;
        }
      }

      const notifications = data.notifications || {};
      const settings = notifications.settings || {};
      const delivery = notifications.historical_delivery || {};
      const paused = Boolean(settings.gmail_backfill_paused);
      if (deliveryProgress) {
        deliveryProgress.textContent = `Historical Telegram alerts: ${formatGmailDeliveryCounts(delivery)}${paused ? ' · paused' : ''}. Current preferences, freshness checks and Telegram opt-in still apply.`;
      }
      if (pauseButton) pauseButton.hidden = !connected || paused;
      if (resumeButton) resumeButton.hidden = !connected || !paused;
      const retryable = Number(delivery.failed || 0) + Number(delivery.dead || 0) + Number(delivery.cancelled || 0);
      if (retryButton) retryButton.hidden = !connected || retryable === 0;
    } catch (error) {
      if (status) status.textContent = error.message || 'Could not load Gmail integration status.';
    }
  }

  async function updateGoogleAlertsGmailBackfill(action) {
    const status = $('googleAlertsGmailDeliveryProgress');
    const buttons = [
      $('pauseGoogleAlertsBackfillBtn'), $('resumeGoogleAlertsBackfillBtn'),
      $('retryGoogleAlertsBackfillBtn'),
    ].filter(Boolean);
    buttons.forEach(button => { button.disabled = true; });
    try {
      const response = await authClient.request(`/integrations/google-alerts/gmail/notifications/${action}`, { method: 'POST' });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Could not ${action} historical Telegram alerts.`);
      if (status && action === 'retry') status.textContent = `${Number(data.requeued || 0)} failed historical notification(s) requeued. Delivery checks will run again before sending.`;
      await loadGoogleAlertsGmailStatus();
    } catch (error) {
      if (status) status.textContent = error.message || 'Could not update historical Telegram delivery.';
    } finally {
      buttons.forEach(button => { button.disabled = false; });
    }
  }

  async function disconnectGoogleAlertsGmail() {
    const button = $('disconnectGoogleAlertsGmailBtn');
    if (!window.confirm('Disconnect personal Gmail? This revokes the grant where possible and deletes Gmail-only credentials, sync metadata and private Gmail discoveries. Public jobs discovered independently are retained.')) return;
    if (button) button.disabled = true;
    try {
      const response = await authClient.request('/integrations/google-alerts/gmail/disconnect', { method: 'POST' });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || 'Could not disconnect personal Gmail.');
      await loadGoogleAlertsGmailStatus();
      showToast('Personal Gmail disconnected and Gmail-only data cleanup completed.', 'success');
    } catch (error) {
      showToast(error.message || 'Could not disconnect personal Gmail.', 'error', 7000);
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function connectGoogleAlertsGmail() {
    const consent = $('googleAlertsGmailDataUseConsent');
    const button = $('connectGoogleAlertsGmailBtn');
    const status = $('googleAlertsGmailStatus');
    if (!consent || !consent.checked) {
      if (status) status.textContent = 'Read the Google Alerts data-use notice and confirm it before connecting Gmail.';
      return;
    }
    if (button) button.disabled = true;
    try {
      const response = await authClient.request('/integrations/google-alerts/gmail/consent', {
        method: 'POST',
        body: {
          accepted: true,
          disclosure_version: GOOGLE_ALERTS_GMAIL_DISCLOSURE_VERSION,
        },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(authClient.formatErrorDetail(data.detail) || 'Could not record Gmail data-use consent.');
      window.location.assign(`${API}/integrations/google-alerts/gmail/connect`);
    } catch (error) {
      if (status) status.textContent = error.message || 'Could not record Gmail data-use consent.';
      if (button) button.disabled = false;
    }
  }

  async function updateTelegramNotificationSetting() {
    const toggle = $('telegramNotificationsEnabled');
    const status = $('telegramNotificationSettingsStatus');
    if (!toggle) return;
    toggle.disabled = true;
    try {
      const response = await authClient.request('/notifications/settings', {
        method: 'PUT', body: { enabled: Boolean(toggle.checked) },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || 'Could not update notification settings.');
      if (status) status.textContent = data.settings.enabled
        ? 'Job alerts are on. Only jobs discovered after now are eligible; older jobs will not be sent.'
        : 'Job alerts are off. No further member alerts will be sent.';
    } catch (error) {
      toggle.checked = !toggle.checked;
      if (status) status.textContent = error.message || 'Could not update notification settings.';
    } finally {
      await loadTelegramStatus();
    }
  }

  async function createTelegramLink() {
    const status = $('telegramConnectionStatus');
    const button = $('createTelegramLinkBtn');
    const anchor = $('openTelegramLink');
    if (button) button.disabled = true;
    if (status) status.textContent = 'Generating a secure, one-time link…';
    try {
      const response = await authClient.request('/telegram/link', { method: 'POST' });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || 'Could not create Telegram link.');
      if (anchor) {
        anchor.href = data.url;
        anchor.hidden = false;
        anchor.innerHTML = `<span>Open <em class="brand-word">Break-up</em> in Telegram (link expires in ${Math.ceil(data.expires_in_seconds / 60)} minutes)</span>`;
      }
      if (status) status.textContent = 'Link created. Open it in Telegram and press Start. Return here and refresh the connection status. Generate a new link if this one expires.';
    } catch (error) {
      if (status) status.textContent = error.message || 'Could not create Telegram link.';
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function disconnectTelegram() {
    const status = $('telegramConnectionStatus');
    const button = $('disconnectTelegramBtn');
    if (button) button.disabled = true;
    try {
      const response = await authClient.request('/telegram/link', { method: 'DELETE' });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || 'Could not disconnect Telegram.');
      const anchor = $('openTelegramLink');
      if (anchor) { anchor.hidden = true; anchor.removeAttribute('href'); }
      if (status) status.textContent = 'Telegram has been disconnected from this account.';
      await loadTelegramStatus();
    } catch (error) {
      if (status) status.textContent = error.message || 'Could not disconnect Telegram.';
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function parseResumeForSuggestions() {
    const input = $('resumeUploadInput');
    const status = $('resumeParseStatus');
    const file = input?.files?.[0];
    if (!file) {
      if (status) status.textContent = 'Choose a PDF or DOCX resume first.';
      return;
    }
    if (status) status.textContent = 'Reading resume and extracting suggestions…';
    const body = new FormData();
    body.append('file', file);
    try {
      const response = await authClient.request('/preferences/resume', { method: 'POST', body });
      if (response.status === 401) { window.location.reload(); return; }
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.detail || 'Could not parse this resume.');
      const suggestions = result.suggestions || {};
      const mergeTags = (containerId, values) => {
        const existing = tagInputs[containerId]?.getTags() || [];
        const merged = [...existing];
        for (const value of (values || [])) {
          if (!merged.some(item => item.toLowerCase() === value.toLowerCase())) merged.push(value);
        }
        tagInputs[containerId]?.setTags(merged);
      };
      // Existing user edits take precedence; resume suggestions only fill empty controls.
      mergeTags('rolesTagContainer', suggestions.target_roles);
      mergeTags('locationsTagContainer', suggestions.locations);
      mergeTags('skillsTagContainer', suggestions.skills);
      const exp = $('cfgCandidateExp');
      if (exp && !exp.value && suggestions.candidate_experience_years != null) {
        exp.value = suggestions.candidate_experience_years;
      }
      const remote = $('cfgRemoteOnly');
      if (remote && suggestions.remote_only === true) remote.checked = true;
      const missing = result.missing_required_fields || [];
      if (status) {
        status.textContent = `Suggestions added for review. ${missing.length ? 'Still add: ' + missing.join(' and ') + '. ' : ''}Nothing has been saved yet. Review the fields, edit as needed, then choose Save Preferences.`;
      }
      input.value = '';
    } catch (error) {
      if (status) status.textContent = error.message || 'Resume parsing failed. You can still enter preferences manually.';
    }
  }

  let linkedinPreferencesRequest = 0;

  function resetLinkedinPreferencesReview() {
    if ($('linkedinPreferencesReview')) $('linkedinPreferencesReview').hidden = true;
    $('linkedinPreferencesSuggestions')?.replaceChildren();
  }

  async function parseLinkedinPreferences() {
    const file = $('linkedinPreferencesFile')?.files?.[0];
    const status = $('linkedinPreferencesStatus');
    const button = $('linkedinPreferencesParse');
    const request = ++linkedinPreferencesRequest;
    resetLinkedinPreferencesReview();
    if (!file || !/\.zip$/i.test(file.name)) {
      if (status) status.textContent = 'Choose a LinkedIn export ZIP first.';
      return;
    }
    if (file.size > 20 * 1024 * 1024) {
      if (status) status.textContent = 'The ZIP must be no larger than 20 MB.';
      return;
    }
    if (button) button.disabled = true;
    if (status) status.textContent = 'Finding suggestions…';
    const body = new FormData();
    body.append('file', file);
    try {
      const response = await authClient.request('/preferences/linkedin', { method: 'POST', body });
      if (response.status === 401) { window.location.reload(); return; }
      const result = await response.json().catch(() => ({}));
      if (request !== linkedinPreferencesRequest) return;
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'Could not read this ZIP.');
      const list = $('linkedinPreferencesSuggestions');
      let count = 0;
      for (const [key, title] of [['target_roles', 'Target roles'], ['skills', 'Skills']]) {
        const values = Array.isArray(result.suggestions?.[key]) ? result.suggestions[key] : [];
        if (!values.length || !list) continue;
        const group = document.createElement('fieldset');
        const legend = document.createElement('legend');
        legend.textContent = title;
        group.appendChild(legend);
        values.forEach(value => {
          if (typeof value !== 'string') return;
          const label = document.createElement('label');
          label.style.display = 'block';
          const checkbox = document.createElement('input');
          checkbox.type = 'checkbox';
          checkbox.checked = true;
          checkbox.dataset.linkedinField = key;
          checkbox.value = value;
          label.append(checkbox, document.createTextNode(` ${value}`));
          group.appendChild(label);
          count++;
        });
        list.appendChild(group);
      }
      if (count && $('linkedinPreferencesReview')) $('linkedinPreferencesReview').hidden = false;
      if (status) status.textContent = count ? 'Review the suggestions below. Nothing has been saved.' : 'No matching role or skill suggestions found in this export.';
    } catch (error) {
      if (request === linkedinPreferencesRequest && status) status.textContent = error.message || 'Could not read this ZIP.';
    } finally {
      if (button) button.disabled = false;
    }
  }

  function applyLinkedinPreferences() {
    const selected = $('linkedinPreferencesSuggestions')?.querySelectorAll('input[data-linkedin-field]:checked') || [];
    let added = 0;
    let skipped = 0;
    for (const [field, container] of [['target_roles', 'rolesTagContainer'], ['skills', 'skillsTagContainer']]) {
      const tags = tagInputs[container];
      if (!tags) continue;
      const merged = tags.getTags();
      for (const input of selected) {
        if (input.dataset.linkedinField !== field || merged.some(value => value.toLowerCase() === input.value.toLowerCase())) continue;
        if (merged.length >= 100) { skipped++; continue; }
        merged.push(input.value);
        added++;
      }
      tags.setTags(merged);
    }
    resetLinkedinPreferencesReview();
    if ($('linkedinPreferencesFile')) $('linkedinPreferencesFile').value = '';
    if ($('linkedinPreferencesStatus')) $('linkedinPreferencesStatus').textContent = `${added} suggestion(s) added to the form.${skipped ? ' Some were skipped because the 100-item limit was reached.' : ''} Review your preferences and select Save My Preferences to save.`;
  }

  async function savePreferences() {
    let payload;
    try {
      payload = state.isAdmin ? collectPreferencesPayload() : collectUserPreferencesPayload();
    } catch (error) {
      const message = error.message || 'Please check the configuration fields.';
      if ($('saveStatusMessage')) $('saveStatusMessage').textContent = message;
      showToast(message, 'error', 7000);
      return;
    }
    if ($('saveStatusMessage')) $('saveStatusMessage').textContent = 'Saving preferences…';

    if (!state.isAdmin) {
      const missing = [];
      if (!payload.target_roles?.length) missing.push('at least one target role');
      if (!payload.work_modes?.length) missing.push('at least one preferred work mode');
      const missingScopes = [];
      for (const mode of PROFILE_WORK_MODES) {
        const required = payload.work_modes?.includes(mode);
        const values = payload.work_mode_locations?.[mode] || [];
        const invalid = required && !values.length;
        const error = document.querySelector(`[data-mode-location-error="${CSS.escape(mode)}"]`);
        if (error) error.hidden = !invalid;
        if (invalid) missingScopes.push(mode);
      }
      const locationStatus = $('workModeLocationStatus');
      if (missingScopes.length) {
        const message = `Choose a location scope for each selected mode: ${missingScopes.join(', ')}.`;
        if (locationStatus) locationStatus.textContent = message;
        const first = PROFILE_MODE_LOCATION_INPUTS[missingScopes[0]]?.[1];
        if (first) $(first)?.focus();
      } else if (locationStatus) {
        locationStatus.textContent = missing.length ? `Add ${missing.join(' and ')} before saving your preferences.` : '';
      }
      if (missing.length || missingScopes.length) {
        const message = missingScopes.length
          ? `Choose a location scope for ${missingScopes.join(', ')} before saving your preferences.`
          : `Add ${missing.join(' and ')} before saving your preferences.`;
        if ($('saveStatusMessage')) $('saveStatusMessage').textContent = message;
        showToast(message, 'error', 7000);
        return;
      }
    }

    try {
      const response = await authClient.request(state.isAdmin ? '/config' : '/preferences', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });

      if (response.status === 401) {
        window.location.reload();
        return;
      }
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}));
        const detail = typeof errorData.detail === 'string' ? errorData.detail.trim() : '';
        const message = (detail || `Save failed (HTTP ${response.status}).`).slice(0, 320);
        showToast(message, 'error', 7000);
        if ($('saveStatusMessage')) $('saveStatusMessage').textContent = message;
        return;
      }

      const data = await response.json();
      state.config = data.config || data.preferences;
      populatePreferencesForm();
      if (!state.isAdmin) {
        const notice = $('userOnboardingNotice');
        if (notice) notice.hidden = true;
        window.showSection?.('jobsSection', true);
      }
      void loadJobsFeed({ refreshSummary: true, preferencesSaved: true });
      showToast('Preferences saved successfully. Your personalized matching has been updated.', 'success');
      if ($('saveStatusMessage')) $('saveStatusMessage').textContent = 'Saved.';
    } catch (e) {
      showToast('Backend API unreachable', 'error');
      if ($('saveStatusMessage')) $('saveStatusMessage').textContent = 'API unreachable.';
    }
  }

  // =========================================================================
  // 14. API Fetchers & Live Background Polling
  // =========================================================================
  async function loadConfig() {
    try {
      const res = await authClient.request(state.isAdmin ? '/config' : '/preferences', { cache: 'no-store' });
      if (res.status === 401) { window.location.reload(); return; }
      if (!res.ok) throw new Error('Config endpoint unavailable');
      const data = await res.json();
      const previousThreshold = state.config?.match_threshold ?? 55;
      state.config = data.config || data.preferences;
      populatePreferencesForm();
      if (state.isAdmin && state.pagination && previousThreshold !== (state.config?.match_threshold ?? 55)) renderFeed();
      const onboardingNotice = $('userOnboardingNotice');
      if (onboardingNotice) onboardingNotice.hidden = Boolean(data.preferences?.onboarding_complete || state.isAdmin);
      const resumePanel = $('resumeAssistPanel');
      if (resumePanel) resumePanel.hidden = Boolean(state.isAdmin || data.preferences?.onboarding_complete);
      const linkedinPanel = $('linkedinPreferencesPanel');
      if (linkedinPanel) linkedinPanel.hidden = Boolean(state.isAdmin);
      const telegramPanel = $('telegramConnectPanel');
      if (telegramPanel) telegramPanel.hidden = Boolean(state.isAdmin);
      // Empty preferences no longer block the feed. Members can browse the
      // shared inventory first and personalize matching when ready.
    } catch (e) {
      state.config = null;
      showToast('Live backend configuration unavailable. Check the dashboard API URL.', 'error', 5000);
    }
  }

  function jobsFeedParams() {
    const sortParameters = {
      newest: { sort_by: 'created_at', sort_order: 'desc' },
      match: { sort_by: 'match_score', sort_order: 'desc' },
      company: { sort_by: 'company', sort_order: 'asc' },
    }[state.filters.sort] || { sort_by: 'created_at', sort_order: 'desc' };
    // The API defaults to shared inventory or matches using the session and saved preferences.
    const params = new URLSearchParams({
      minutes: '4320',
      page: String(state.feedPage),
      per_page: String(state.feedPageSize),
      status: state.filters.status,
      sort_by: sortParameters.sort_by,
      sort_order: sortParameters.sort_order,
    });
    const searchQuery = String(state.filters.search || '').trim();
    if (searchQuery) params.set('search', searchQuery);
    if (state.activeSection === 'hiringPostsSection') {
      params.set('source', 'hackernews');
      params.set('hiring_posts_only', 'true');
    }
    else if (state.filters.source) params.set('source', state.filters.source);
    if (state.filters.roleCategory.length) params.set('role_category', state.filters.roleCategory.join('||'));
    if (state.filters.experienceBand) params.set('experience_band', state.filters.experienceBand);
    if (state.filters.minScore > 0) params.set('min_score', String(state.filters.minScore));
    if (state.filters.maxAge > 0) params.set('max_age_hours', String(state.filters.maxAge));
    else params.set('all_time', 'true');
    if (state.filters.alertableOnly) params.set('alertable_only', 'true');
    if (state.filters.locations.length) params.set('location', state.filters.locations.join('||'));
    if (state.filters.workModes.length) params.set('work_mode', state.filters.workModes.join('||'));
    return params;
  }

  function cancelJobsFeed() {
    clearTimeout(jobsSearchTimer);
    jobsSearchTimer = null;
    clearTimeout(jobsFeedFilterTimer);
    jobsFeedFilterTimer = null;
    clearTimeout(personalizationPollTimer);
    personalizationPollTimer = null;
    jobsFeedRequest?.controller.abort();
    jobsFeedRequest = null;
  }

  function scheduleJobsFeed(options) {
    clearTimeout(jobsFeedFilterTimer);
    setFeedRefreshing(true);
    jobsFeedFilterTimer = window.setTimeout(() => {
      jobsFeedFilterTimer = null;
      void loadJobsFeed(options);
    }, 250);
  }

  function syncFeedViewButtons() {
    const hiringPostsView = state.activeSection === 'hiringPostsSection';
    const toolbar = document.querySelector('.feed-filter-toolbar');
    const search = $('searchInput');
    const feed = $('jobsListContainer');
    const pagination = $('feedPagination');
    toolbar?.setAttribute('aria-label', hiringPostsView ? 'Hiring Post Search and Filters' : 'Job Search and Filters');
    search?.setAttribute('aria-label', hiringPostsView ? 'Search hiring posts' : 'Search jobs');
    feed?.setAttribute('aria-label', hiringPostsView ? 'Relevant hiring posts' : 'Job opportunities');
    pagination?.setAttribute('aria-label', hiringPostsView ? 'Hiring post pages' : 'Job feed pages');
    $('refreshFeedBtn')?.setAttribute('title', hiringPostsView ? 'Refresh hiring posts' : 'Refresh live feed');
    document.querySelectorAll('[data-feed-status]').forEach(button => {
      const active = button.dataset.feedStatus === state.filters.status;
      button.textContent = button.dataset.feedStatus === 'matched'
        ? 'Matched'
        : (hiringPostsView ? 'All posts' : (state.isAdmin ? 'All jobs' : 'All relevant'));
      button.classList.toggle('active', active);
      button.setAttribute('aria-pressed', String(active));
    });
  }

  function requestJobsPage(path) {
    const controller = new AbortController();
    const request = { path, controller, startedAt: performance.now(), timedOut: false };
    const timeout = window.setTimeout(() => {
      request.timedOut = true;
      controller.abort();
    }, 20_000);
    request.promise = authClient.request(path, { cache: 'no-store', signal: controller.signal })
      .then(response => {
        if (response.status === 401) return null;
        if (!response.ok) {
          const error = new Error(`Jobs endpoint unavailable (HTTP ${response.status})`);
          error.status = response.status;
          throw error;
        }
        return response.json();
      })
      .catch(error => {
        if (!request.timedOut) throw error;
        const timeoutError = new Error('Jobs request timed out');
        timeoutError.name = 'TimeoutError';
        throw timeoutError;
      })
      .finally(() => window.clearTimeout(timeout));
    return request;
  }

  async function loadDailySummary(refresh) {
    if (dailySummaryRequest && !refresh) return;
    dailySummaryRequest?.abort();
    const controller = new AbortController();
    dailySummaryRequest = controller;
    try {
      const response = await authClient.request('/daily-summary', { cache: 'no-store', signal: controller.signal });
      if (controller.signal.aborted) return;
      if (response.status === 401) { window.location.reload(); return; }
      if (!response.ok) return;
      const summary = await response.json();
      if (controller.signal.aborted) return;
      state.summary = summary;
      updateTelemetry(summary.total_jobs_discovered ?? 0, summary.matched_jobs ?? 0, summary.alerts_sent ?? 0, 'Live Feed');
    } catch {
      // Keep the last counters when the summary is temporarily unavailable.
    } finally {
      if (dailySummaryRequest === controller) dailySummaryRequest = null;
    }
  }

  async function loadJobsFeed({ refreshSummary = false, preferencesSaved = false, personalizationRetry = false } = {}) {
    if (signingOut) return;
    if (!personalizationRetry) personalizationPollCount = 0;
    const params = jobsFeedParams();
    const path = '/jobs?' + params.toString();
    cancelJobsFeed();
    const request = requestJobsPage(path);
    jobsFeedRequest = request;
    if (!state.pagination) renderFeedLoading();
    else setFeedRefreshing(true);
    renderActiveFiltersBar();

    try {
      const jobsData = await request.promise;
      if (jobsFeedRequest !== request) return;
      if (!jobsData) { window.location.reload(); return; }

      state.personalizationPending = jobsData.personalization_pending === true;
      if (state.personalizationPending && state.activeSection !== 'hiringPostsSection' && personalizationPollCount < 60) {
        const pollDelay = Math.min(5000 * (personalizationPollCount + 1), 30000);
        personalizationPollCount += 1;
        personalizationPollTimer = window.setTimeout(() => {
          personalizationPollTimer = null;
          void loadJobsFeed({ personalizationRetry: true });
        }, pollDelay);
      } else if (!state.personalizationPending) {
        personalizationPollCount = 0;
      }
      const previousSelection = state.jobs.find(job => job.id === state.selectedJobId);
      state.jobs = (jobsData.jobs || []).map(normalizeJob).filter(Boolean);
      state.pagination = jobsData.pagination || {
        page: state.feedPage, per_page: state.feedPageSize,
        total: state.jobs.length, total_pages: 1,
        has_previous: false, has_next: false,
      };
      state.feedPage = state.pagination.page || state.feedPage;
      state.isStaticFallback = false;

      if (!state.summary) updateTelemetry(0, 0, 0, 'Live Feed');
      setFeedRefreshing(false);
      renderFeed();
      const selection = state.jobs.find(job => job.id === state.selectedJobId);
      if (previousSelection && selection && JSON.stringify(previousSelection) !== JSON.stringify(selection)) {
        showJobInspector(selection, false);
      }
      if (refreshSummary || !state.summary) void loadDailySummary(refreshSummary);
    } catch (err) {
      if (jobsFeedRequest !== request) return;
      if (err?.name === 'AbortError') return;
      console.warn('Jobs feed update failed', {
        status: err?.status || null,
        timedOut: err?.name === 'TimeoutError',
        durationMs: Math.round(performance.now() - request.startedAt),
        roleCount: state.filters.roleCategory.length,
        locationCount: state.filters.locations.length,
        hasSearch: Boolean(state.filters.search.trim()),
      });
      state.feedPage = state.pagination?.page || 1;
      if (!state.pagination) {
        updateTelemetry(0, 0, 0, 'Feed Offline');
        renderFeed();
      }
      if (state.activeSection === 'jobsSection' || state.activeSection === 'hiringPostsSection' || preferencesSaved) {
        showToast(state.pagination
          ? (preferencesSaved
            ? 'Preferences were saved, but jobs could not be refreshed. Showing the last loaded jobs.'
            : err?.name === 'TimeoutError'
              ? 'Job filtering timed out. Showing the last loaded results.'
              : err?.status
                ? `Jobs service error (HTTP ${err.status}). Showing the last loaded results.`
                : 'Could not update jobs. Showing the last loaded results.')
          : (preferencesSaved
            ? 'Preferences were saved, but live jobs are unavailable. Try Sync again.'
            : 'Live jobs are unavailable. Try Sync again.'), 'error', 6000);
      }
    } finally {
      if (jobsFeedRequest === request) {
        jobsFeedRequest = null;
        setFeedRefreshing(false);
      }
    }
  }

  function setFeedRefreshing(isRefreshing) {
    $('refreshFeedBtn')?.classList.toggle('is-loading', isRefreshing);
    const container = $('jobsListContainer');
    if (container) {
      container.classList.toggle('is-loading-results', isRefreshing);
      container.setAttribute('aria-busy', String(isRefreshing));
    }
    $('feedPagination')?.setAttribute('aria-busy', String(isRefreshing));
  }

  function renderFeedLoading() {
    const container = $('jobsListContainer');
    if (!container) return;
    container.innerHTML = Array.from({ length: 3 }, () => `
      <div class="opportunity-skeleton" aria-hidden="true">
        <span class="skeleton-score"></span>
        <span class="skeleton-content"><span></span><span></span><span></span></span>
        <span class="skeleton-action"></span>
      </div>`).join('');
    setFeedRefreshing(true);
  }

  const sourceToolLoaders = {
    sourceBoardTools: loadDiscoveredBoards,
    sourceImportTools: () => Promise.all([
      loadGlobalDiscoveryCompanies(),
      loadGlobalDiscoveryCandidates(), loadCompanyWatchManifest(),
    ]),
    sourceDiagnostics: () => {
      renderSourceDiagnostics();
      return Promise.all([
        loadWorkdayInventoryStatus(), loadBoardSchedulerStatus(),
        loadTheirStackApiBudgetStatus(),
      ]);
    },
    hirebaseBudgetPanel: loadHirebaseBudgetStatus,
  };

  function loadOpenSourceTools() {
    for (const [id, load] of Object.entries(sourceToolLoaders)) {
      if ($(id)?.open) void load();
    }
  }

  async function loadSourceStatusTelemetry(force = false) {
    if (!state.isAdmin) {
      state.sourceStatus = [];
      return;
    }
    if (state.activeSection !== 'sourcesSection') return;
    const tree = $('sourceOverviewTable');
    if (!force && (sourceHealthSaving || tree.contains(document.activeElement))) return;
    try {
      const [res] = await Promise.all([
        authClient.request('/source-status', { cache: 'no-store' }),
        loadBoardSchedulerStatus(),
      ]);
      if (res.status === 401) { window.location.reload(); return; }
      if (!res.ok) throw new Error();
      const data = await res.json();
      state.sourceStatus = data.sources || [];
      state.sourceStatusError = false;
    } catch (e) {
      state.sourceStatus = [
        { source: 'linkedin', runtime: { running: false, error: 'Dashboard API unavailable', last_success: null }, jobs_seen: 0, new_jobs: 0 },
        { source: 'naukri', runtime: { running: false, error: 'Dashboard API unavailable', last_success: null }, jobs_seen: 0, new_jobs: 0 },
        { source: 'greenhouse', runtime: { running: false, error: 'Dashboard API unavailable', last_success: null }, jobs_seen: 0, new_jobs: 0 },
        { source: 'instahyre', runtime: { running: false, error: 'Dashboard API unavailable', last_success: null }, jobs_seen: 0, new_jobs: 0 },
        { source: 'theirstack_api', runtime: { running: false, error: 'Dashboard API unavailable', last_success: null }, jobs_seen: 0, new_jobs: 0 },
      ];
    }
    if (state.activeSection === 'sourcesSection') {
      renderSourceHealth();
      loadOpenSourceTools();
    }
  }

  function revealSourcePanel(sectionId, panelId) {
    if (!state.isAdmin) return;
    window.showSection(sectionId);
    const panel = $(panelId);
    if (!panel) return;
    panel.open = true;
    panel.querySelector('summary')?.focus({ preventScroll: true });
    panel.scrollIntoView({ block: 'start' });
  }

  async function loadWorkdayInventoryStatus() {
    if (!state.isAdmin) return;
    const target = $('workdayInventoryStatus');
    if (!target) return;
    try {
      const response = await authClient.request('/workday/inventory-status', { cache: 'no-store' });
      if (!response.ok) throw new Error(`Workday inventory status unavailable (HTTP ${response.status}).`);
      const data = await response.json();
      const boards = data.boards || [];
      target.textContent = boards.length
        ? boards.map(board => {
          const progress = ['truncated', 'in_progress_incomplete'].includes(board.status)
            ? `INCOMPLETE${board.status === 'in_progress_incomplete' ? ' · remaining partitions still processing' : ''}: ${board.truncated_reason || 'facet partition required'}`
            : board.status === 'complete'
              ? `Inventory completed; next weekly refresh ${board.next_inventory_due_at || 'not scheduled'}`
              : board.status === 'in_progress'
                ? `Next inventory offset ${Number(board.next_inventory_offset || 0).toLocaleString()} · next page after ${board.next_inventory_due_at || 'the throttle window'}`
                : 'Inventory scan not started';
          const partitions = board.facet_partitioned
            ? ` · facet partitions pending ${Number(board.pending_facet_partitions || 0)}${board.active_facet_query ? ` · active ${JSON.stringify(board.active_applied_facets || {})}` : ''}`
            : '';
          return `${board.company} (${board.board_key}): ${progress} · reported total ${board.reported_total ?? 'unknown'} · facets ${Number(board.facets_available || 0)}${partitions}`;
        }).join(' | ')
        : 'No Workday employer boards are configured.';
    } catch (error) {
      target.textContent = error.message || 'Workday inventory progress unavailable.';
    }
  }

  async function loadHirebaseBudgetStatus() {
    if (!state.isAdmin) return;
    const target = $('hirebaseBudgetStatus');
    if (!target) return;
    try {
      const response = await authClient.request('/hirebase/status', { cache: 'no-store' });
      if (!response.ok) throw new Error(`Budget status unavailable (HTTP ${response.status}).`);
      const data = await response.json();
      const budget = data.budget || {};
      const usage = Number(budget.locally_counted_period_jobs || 0);
      const today = Number(budget.locally_counted_today_jobs || 0);
      const linkedinToday = Number((budget.provider_today || {}).linkedin || 0);
      target.textContent = `LinkedIn fallback: ${data.source_enabled ? 'enabled' : 'disabled'} · API key: ${data.api_key_configured ? 'configured on server' : 'not configured'} · Local budget: ${usage}/${budget.monthly_hard_cap || 500} this billing period · ${today}/${budget.daily_hard_cap || 20} today · LinkedIn: ${linkedinToday}/${budget.per_provider_daily_cap || 20} today. Queries are estimated before search; uncertain requests remain reserved.`;
    } catch (error) {
      target.textContent = error.message || 'Hirebase budget status unavailable.';
    }
  }

  async function loadTheirStackApiBudgetStatus() {
    if (!state.isAdmin) return;
    const target = $('theirStackApiBudgetStatus');
    if (!target) return;
    try {
      const response = await authClient.request('/theirstack-api/status', { cache: 'no-store' });
      if (!response.ok) throw new Error(`Budget status unavailable (HTTP ${response.status}).`);
      const data = await response.json();
      const budget = data.budget || {};
      const pending = Number(budget.pending_jobs || 0);
      const uncertain = Number(budget.uncertain_requests || 0);
      const remaining = budget.last_provider_credits_remaining != null && Number.isFinite(Number(budget.last_provider_credits_remaining))
        ? ` · Last provider balance: ${budget.last_provider_credits_remaining}`
        : '';
      target.textContent = `API key: ${data.api_key_configured ? 'configured on server' : 'not configured'} · Source: ${data.source_enabled ? 'enabled' : 'disabled'} · Local usage: ${budget.locally_counted_period_credits || 0}/${budget.monthly_hard_cap || 200} this UTC month · ${budget.locally_counted_today_credits || 0}/${budget.daily_hard_cap || 8} today · pending jobs: ${pending} · uncertain reservations: ${uncertain}${remaining} · last request: ${budget.last_request_at || 'not yet run'}. Each returned job costs one provider credit.`;
    } catch (error) {
      target.textContent = error.message || 'TheirStack API budget status unavailable.';
    }
  }

  async function estimateHirebase(provider, button) {
    const results = $('hirebaseEstimateResults');
    if (!button || !results) return;
    button.disabled = true;
    results.textContent = `Estimating ${provider} results. This endpoint does not spend job credits…`;
    try {
      const response = await authClient.request('/hirebase/estimate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ provider, limit: 4 }),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || `Estimate failed (HTTP ${response.status}).`);
      results.textContent = `${provider}: estimated ${Number(data.estimated_job_credits || 0)} result credits for a maximum ${data.result_limit} result query. Estimate cost: ${data.estimate_costs_job_credits}. Run is not started.`;
      await loadHirebaseBudgetStatus();
    } catch (error) {
      results.textContent = error.message || `${provider} estimate failed.`;
    } finally {
      button.disabled = false;
    }
  }

  function renderDiscoveredBoards() {
    const tbody = $('discoveredBoardsTableBody');
    if (!tbody) return;
    const boards = state.discoveredBoards || [];
    if (!boards.length) {
      tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:var(--space-12);">No discovered boards yet. Add a company website above.</td></tr>';
      return;
    }
    tbody.innerHTML = boards.map(board => {
      const collector = board.collector_available
        ? `<span style="color:var(--status-success);">${esc(board.collector_source)} available</span>`
        : '<span style="color:var(--text-muted);">Discovery only</span>';
      const review = esc(board.review_status || 'discovered');
      const verifyButton = board.collector_available && board.review_status !== 'verified' && board.review_status !== 'active'
        ? `<button type="button" class="btn-pill btn-pill-secondary board-verify-btn" data-board-id="${esc(board.id)}">Verify endpoint</button>`
        : '';
      const activateButton = board.review_status === 'verified'
        ? `<button type="button" class="btn-pill btn-pill-primary board-activate-btn" data-board-id="${esc(board.id)}">Activate source</button>`
        : '';
      const actions = board.review_status === 'active'
        ? `<span style="color:var(--status-success);">Active</span><button type="button" class="btn-pill btn-pill-secondary board-disable-btn" data-board-id="${esc(board.id)}">Disable board</button>`
        : `${verifyButton}${activateButton}<button type="button" class="btn-pill btn-pill-secondary board-review-btn" data-board-id="${esc(board.id)}" data-status="reviewed">Mark reviewed</button><button type="button" class="btn-pill btn-pill-secondary board-review-btn" data-board-id="${esc(board.id)}" data-status="rejected">Reject</button>`;
      return `<tr>
        <td><b>${esc(board.company_name)}</b><div style="font-size:11px;color:var(--text-muted);">${esc(board.domain)}</div></td>
        <td>${esc(board.provider)}</td>
        <td><a href="${esc(board.board_url)}" target="_blank" rel="noopener noreferrer">${esc(board.board_key)}</a>${board.directory_last_crawled ? `<div style="font-size:11px;color:var(--text-muted);">Directory snapshot: ${esc(board.directory_last_crawled)}</div>` : ''}</td>
        <td>${collector}</td>
        <td>${review}</td>
        <td><a href="${esc(board.discovered_from)}" target="_blank" rel="noopener noreferrer">Open page</a></td>
        <td style="display:flex;gap:4px;flex-wrap:wrap;">${actions}</td>
      </tr>`;
    }).join('');
    tbody.querySelectorAll('.board-review-btn').forEach(button => {
      button.addEventListener('click', () => reviewDiscoveredBoard(
        Number(button.dataset.boardId), button.dataset.status
      ));
    });
    tbody.querySelectorAll('.board-verify-btn').forEach(button => {
      button.addEventListener('click', () => verifyDiscoveredBoard(Number(button.dataset.boardId), button));
    });
    tbody.querySelectorAll('.board-activate-btn').forEach(button => {
      button.addEventListener('click', () => activateDiscoveredBoard(Number(button.dataset.boardId), button));
    });
    tbody.querySelectorAll('.board-disable-btn').forEach(button => {
      button.addEventListener('click', () => deactivateDiscoveredBoard(Number(button.dataset.boardId), button));
    });
  }

  async function loadGlobalDiscoveryCompanies() {
    if (!state.isAdmin) return;
    try {
      const response = await authClient.request('/discovery/companies?limit=500', { cache: 'no-store' });
      if (!response.ok) throw new Error(`Could not load employers (HTTP ${response.status}).`);
      const data = await response.json();
      state.discoveredCompanies = data.companies || [];
      renderGlobalDiscoveryCandidates();
    } catch (error) {
      const target = $('globalCandidateStatus');
      if (target) target.textContent = error.message || 'Employer list unavailable.';
    }
  }

  async function loadGlobalDiscoveryCandidates() {
    if (!state.isAdmin) return;
    const tbody = $('globalCandidatesTableBody');
    if (tbody && !state.globalCandidates.length) {
      tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:var(--space-10);">Loading unmatched ATS candidates…</td></tr>';
    }
    try {
      const response = await authClient.request('/discovery/global-candidates?limit=500', { cache: 'no-store' });
      if (!response.ok) throw new Error(`Could not load global candidates (HTTP ${response.status}).`);
      const data = await response.json();
      state.globalCandidates = data.candidates || [];
      const counts = state.globalCandidates.reduce((result, candidate) => {
        const status = candidate.review_status || 'unknown';
        result[status] = (result[status] || 0) + 1;
        return result;
      }, {});
      const status = $('globalCandidateStatus');
      if (status) {
        const needsAttention = state.globalCandidates.filter(candidate => candidate.last_error_type).length;
        status.textContent = state.globalCandidates.length
          ? `Loaded ${state.globalCandidates.length} ATS candidate records · ${counts.discovered || 0} discovered · ${counts.linked || 0} linked · ${counts.rejected || 0} rejected. Verification and activation remain separate steps.`
          : 'No unmatched ATS candidates yet. Add a captured public ATS URL above or wait for a discovery source.';
        if (needsAttention && state.globalCandidates.length) {
          status.textContent = status.textContent.replace(
            'Verification and activation remain separate steps.',
            `${needsAttention} need attention. Verification and activation remain separate steps.`
          );
        }
      }
      renderGlobalDiscoveryCandidates();
    } catch (error) {
      if (tbody) tbody.innerHTML = `<tr><td colspan="7" style="color:var(--status-error);padding:var(--space-10);">${esc(error.message || 'Candidate registry unavailable.')}</td></tr>`;
    }
  }

  async function loadCompanyWatchManifest() {
    if (!state.isAdmin) return;
    const status = $('companyWatchManifestStatus');
    const tbody = $('companyWatchManualReviewBody');
    try {
      const response = await authClient.request('/discovery/company-watch/manifest', { cache: 'no-store' });
      if (!response.ok) throw new Error('Could not load Company Watch manifest (HTTP ' + response.status + ').');
      const data = await response.json();
      if (!data.imported) {
        if (status) status.textContent = 'The pinned 100-company manifest has not been imported into this environment.';
        if (tbody) tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:var(--space-8);">No manifest rows imported yet.</td></tr>';
        return;
      }
      const manifest = data.manifest || {};
      const counts = data.classification_counts || {};
      if (status) status.textContent = 'Manifest ' + String(manifest.manifest_sha256 || '').slice(0, 12) + '… · ' +
        Number(manifest.rows_total || 0) + ' rows · ' + Number(counts.candidate_staged || 0) +
        ' ATS candidates staged · ' + Number(counts.manual_review || 0) +
        ' held for manual review. Import never verifies, activates, polls or notifies.';
      const rows = data.manual_review_rows || [];
      if (tbody) tbody.innerHTML = rows.length ? rows.map(row =>
        '<tr><td>' + esc(row.row_number) + '</td><td>' + esc(row.company_name) + '</td><td>' +
        esc(row.country || '—') + '</td><td>' + (row.scan_enabled ? 'Enabled in manifest' : 'Disabled in manifest') +
        '<div style="font-size:11px;color:var(--text-muted);">' + esc(row.scan_mode || '—') + ' · ' +
        esc(row.board_type || '—') + '</div></td><td>' + esc(row.verification_status || 'Not supplied') +
        '<div style="font-size:11px;color:var(--text-muted);">' + esc(row.verification_source || '') +
        '</div></td><td>' + esc(row.review_reason || 'Manual review required') +
        '</td><td><a href="' + esc(row.careers_url) +
        '" target="_blank" rel="noopener noreferrer">Open careers URL</a></td></tr>'
      ).join('') : '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:var(--space-8);">No manual-review rows.</td></tr>';
    } catch (error) {
      if (status) status.textContent = error.message || 'Company Watch manifest status unavailable.';
      if (tbody) tbody.innerHTML = '<tr><td colspan="7" style="color:var(--status-error);padding:var(--space-8);">Manifest review rows unavailable.</td></tr>';
    }
  }

  async function importCompanyWatchManifest(button) {
    const status = $('companyWatchManifestStatus');
    if (!button) return;
    button.disabled = true;
    try {
      if (status) status.textContent = 'Validating the pinned manifest. No database changes yet…';
      const previewResponse = await authClient.request('/discovery/company-watch/import', {
        method: 'POST', body: { dry_run: true },
      });
      const preview = await previewResponse.json().catch(() => ({}));
      if (!previewResponse.ok) throw new Error(preview.detail || 'Manifest validation failed (HTTP ' + previewResponse.status + ').');
      const counts = preview.classification_counts || {};
      const message = 'Validated ' + Number(preview.rows_total || 0) + ' manifest rows. ' +
        Number(counts.candidate_staged || 0) + ' ATS candidates will enter the existing review queue; ' +
        Number(counts.manual_review || 0) + ' records will be retained for manual review. No employers, links, verification, activation, polling, schedule changes or notifications will be created. Import now?';
      if (!window.confirm(message)) {
        if (status) status.textContent = 'Manifest validated. Import cancelled; no database changes were made.';
        return;
      }
      const response = await authClient.request('/discovery/company-watch/import', { method: 'POST', body: {} });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.detail || 'Manifest import failed (HTTP ' + response.status + ').');
      if (status) status.textContent = 'Imported ' + Number(result.rows_total || 0) + ' manifest rows: ' +
        Number(result.candidate_inserted || 0) + ' new candidates, ' +
        Number(result.manual_review_rows || 0) + ' manual-review rows. No employer records, links, verification, activation, schedules or notifications were created.';
      await Promise.all([loadCompanyWatchManifest(), loadGlobalDiscoveryCandidates()]);
    } catch (error) {
      if (status) status.textContent = error.message || 'Company Watch manifest import failed.';
    } finally {
      button.disabled = false;
    }
  }

  function renderGlobalDiscoveryCandidates() {
    const tbody = $('globalCandidatesTableBody');
    if (!tbody) return;
    const candidates = state.globalCandidates || [];
    if (!candidates.length) {
      tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:var(--space-10);">No unmatched ATS candidates yet. Add a captured public ATS URL above or wait for a discovery source.</td></tr>';
      return;
    }
    const companies = state.discoveredCompanies || [];
    tbody.innerHTML = candidates.map(candidate => {
      const linked = candidate.review_status === 'linked';
      const rejected = candidate.review_status === 'rejected';
      const options = companies.map(company =>
        `<option value="${esc(company.id)}">${esc(company.company_name)} (${esc(company.domain)})</option>`
      ).join('');
      const association = linked
        ? `<span style="color:var(--status-success);">Linked to ${esc(candidate.company_name || `company ${candidate.linked_company_id}`)}</span>`
        : rejected ? '<span style="color:var(--text-muted);">Rejected</span>'
          : companies.length
            ? `<select class="number-field-input global-candidate-company" data-candidate-id="${esc(candidate.id)}"><option value="">Choose existing employer…</option>${options}</select>`
            : '<span style="color:var(--text-muted);">Add an employer using the form below before linking.</span>';
      const linkedBoardStatus = candidate.board_review_status || 'unknown';
      const actions = linked
        ? `<span style="color:var(--text-muted);">Board status: ${esc(linkedBoardStatus)}</span>`
        : rejected ? ''
          : `${companies.length ? `<button type="button" class="btn-pill btn-pill-primary global-candidate-link" data-candidate-id="${esc(candidate.id)}">Link employer</button>` : ''}<button type="button" class="btn-pill btn-pill-secondary global-candidate-reject" data-candidate-id="${esc(candidate.id)}">Reject</button>`;
      const manifestContext = candidate.manifest_company_name
        ? '<div style="font-size:11px;color:var(--text-primary);margin-top:3px;">Manifest company: ' +
          esc(candidate.manifest_company_name) + ' · ' + esc(candidate.manifest_country || 'Country not supplied') +
          ' · row ' + esc(candidate.manifest_row_number) + '</div><div style="font-size:11px;color:var(--text-muted);">Identity evidence: ' +
          esc(candidate.manifest_verification_status || 'Not supplied') + ' · ' +
          esc(candidate.manifest_review_reason || 'Review required') + '</div>'
        : '';
      const probeError = candidate.last_error_type
        ? `<div style="font-size:11px;color:var(--status-error);margin-top:3px;">Last probe failed: ${esc(candidate.last_error_type)}</div>`
        : '';
      return `<tr>
        <td>${esc(candidate.provider)}</td>
        <td><a href="${esc(candidate.board_url)}" target="_blank" rel="noopener noreferrer">${esc(candidate.board_key)}</a><div style="font-size:11px;color:var(--text-muted);">${esc(candidate.candidate_host)}</div>${manifestContext}</td>
        <td>${esc(candidate.discovery_method)}<div style="font-size:11px;color:var(--text-muted);">${esc(candidate.source_reference)}</div></td>
        <td>${esc(candidate.source_captured_at || 'Not captured')}</td>
        <td>${esc(candidate.confidence)} · ${esc(candidate.review_status)}${probeError}</td>
        <td>${association}</td>
        <td style="display:flex;gap:4px;flex-wrap:wrap;">${actions}</td>
      </tr>`;
    }).join('');
    tbody.querySelectorAll('.global-candidate-link').forEach(button => {
      button.addEventListener('click', () => {
        const id = Number(button.dataset.candidateId);
        const select = tbody.querySelector(`.global-candidate-company[data-candidate-id="${id}"]`);
        const companyId = Number(select?.value || 0);
        if (!companyId) {
          const status = $('globalCandidateStatus');
          if (status) status.textContent = 'Choose an existing employer before linking this candidate.';
          return;
        }
        void linkGlobalDiscoveryCandidate(id, companyId, button);
      });
    });
    tbody.querySelectorAll('.global-candidate-reject').forEach(button => {
      button.addEventListener('click', () => void rejectGlobalDiscoveryCandidate(Number(button.dataset.candidateId), button));
    });
  }

  async function importGlobalDiscoveryCandidate(event) {
    event.preventDefault();
    const button = $('importGlobalCandidateBtn');
    const status = $('globalCandidateStatus');
    const boardUrl = $('globalCandidateUrl')?.value.trim();
    const method = $('globalCandidateMethod')?.value;
    const sourceReference = $('globalCandidateReference')?.value.trim();
    const capturedInput = $('globalCandidateCapturedAt')?.value;
    if (!boardUrl || !sourceReference) {
      if (status) status.textContent = 'Enter a public ATS URL and its discovery reference.';
      return;
    }
    if (button) button.disabled = true;
    if (status) status.textContent = 'Validating and staging the ATS candidate. No employer will be created.';
    try {
      const capturedAt = capturedInput ? new Date(capturedInput).toISOString() : null;
      const response = await authClient.request('/discovery/global-candidates/import', {
        method: 'POST',
        body: { candidates: [{ board_url: boardUrl, discovery_method: method, source_reference: sourceReference, source_captured_at: capturedAt }] },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Candidate import failed (HTTP ${response.status}).`);
      if (status) status.textContent = `Staged ${data.inserted || 0} new candidate(s), refreshed ${data.updated || 0}, preserved ${data.preserved_terminal || 0} linked/rejected, skipped ${data.skipped || 0}, ignored ${data.already_registered || 0} board(s) already in the employer registry. No employer was created, verified or activated.`;
      if ($('globalCandidateUrl')) $('globalCandidateUrl').value = '';
      if ($('globalCandidateReference')) $('globalCandidateReference').value = '';
      if ($('globalCandidateCapturedAt')) $('globalCandidateCapturedAt').value = '';
      await loadGlobalDiscoveryCandidates();
    } catch (error) {
      if (status) status.textContent = error.message || 'Could not stage ATS candidate.';
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function linkGlobalDiscoveryCandidate(candidateId, companyId, button) {
    if (button) button.disabled = true;
    const status = $('globalCandidateStatus');
    if (status) status.textContent = `Linking candidate ${candidateId} to the selected existing employer…`;
    try {
      const response = await authClient.request(`/discovery/global-candidates/${encodeURIComponent(candidateId)}/link`, {
        method: 'POST', body: { company_id: companyId },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Candidate link failed (HTTP ${response.status}).`);
      if (status) status.textContent = `Linked to ${data.company_name}. Board remains ${data.board_review_status}; verified=${data.verified}; activated=${data.activated}.`;
      await Promise.all([loadGlobalDiscoveryCandidates(), loadDiscoveredBoards()]);
    } catch (error) {
      if (status) status.textContent = error.message || 'Could not link ATS candidate.';
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function rejectGlobalDiscoveryCandidate(candidateId, button) {
    if (!window.confirm('Reject this unmatched ATS candidate? Re-discovery will not revive a rejected candidate.')) return;
    if (button) button.disabled = true;
    const status = $('globalCandidateStatus');
    try {
      const response = await authClient.request(`/discovery/global-candidates/${encodeURIComponent(candidateId)}/review`, {
        method: 'POST', body: { status: 'rejected' },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Candidate rejection failed (HTTP ${response.status}).`);
      if (status) status.textContent = `Candidate ${candidateId} rejected. Future imports will preserve this decision.`;
      await loadGlobalDiscoveryCandidates();
    } catch (error) {
      if (status) status.textContent = error.message || 'Could not reject ATS candidate.';
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function loadDiscoveredBoards() {
    if (!state.isAdmin) return;
    const tbody = $('discoveredBoardsTableBody');
    if (tbody && !state.discoveredBoards?.length) {
      tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:var(--space-12);">Loading discovered boards…</td></tr>';
    }
    try {
      const response = await authClient.request('/discovery/boards?limit=100', { cache: 'no-store' });
      if (!response.ok) throw new Error(`Could not load boards (HTTP ${response.status}).`);
      const data = await response.json();
      state.discoveredBoards = data.boards || [];
      renderDiscoveredBoards();
    } catch (error) {
      if (tbody) tbody.innerHTML = `<tr><td colspan="7" style="color:var(--status-error);padding:var(--space-12);">${esc(error.message || 'Board registry unavailable.')}</td></tr>`;
    }
  }

  async function discoverCompanyBoards(event) {
    event.preventDefault();
    const button = $('discoverCompanyBtn');
    const status = $('boardDiscoveryStatus');
    const careersUrl = $('discoveryCareersUrl')?.value.trim();
    if (!careersUrl) return;
    if (button) button.disabled = true;
    if (status) status.textContent = 'Detecting and verifying the employer board…';
    try {
      const response = await authClient.request('/discovery/boards/add-url', {
        method: 'POST',
        body: { url: careersUrl },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Discovery failed (HTTP ${response.status}).`);
      if (status) status.textContent = `${data.company_name} · ${data.provider}: ${data.board_url} · ${data.review_status === 'active' ? 'Scanning enabled; first inventory is silent.' : 'Saved for review.'}`;
      if ($('discoveryCareersUrl')) $('discoveryCareersUrl').value = '';
      await Promise.all([loadDiscoveredBoards(), loadSourceStatusTelemetry()]);
    } catch (error) {
      if (status) status.textContent = error.message || 'Company discovery failed.';
      showToast(error.message || 'Company discovery failed.', 'error', 7000);
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function verifyDiscoveredBoard(boardId, button) {
    if (button) button.disabled = true;
    if ($('boardDiscoveryStatus')) $('boardDiscoveryStatus').textContent = `Checking public ATS endpoint for board ${boardId}…`;
    try {
      const response = await authClient.request(`/discovery/boards/${encodeURIComponent(boardId)}/verify`, { method: 'POST' });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Board verification failed (HTTP ${response.status}).`);
      if ($('boardDiscoveryStatus')) $('boardDiscoveryStatus').textContent = `${data.provider}: endpoint verified, ${data.jobs_observed} public listing(s) visible. Scheduler is still disabled.`;
      await loadDiscoveredBoards();
    } catch (error) {
      if ($('boardDiscoveryStatus')) $('boardDiscoveryStatus').textContent = error.message || 'Board verification failed.';
      showToast(error.message || 'Board verification failed.', 'error', 7000);
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function deactivateDiscoveredBoard(boardId, button) {
    if (!window.confirm('Disable this employer board? Other boards using the same ATS will continue running.')) return;
    if (button) button.disabled = true;
    const status = $('boardDiscoveryStatus');
    if (status) status.textContent = `Disabling board ${boardId}…`;
    try {
      const response = await authClient.request(`/discovery/boards/${encodeURIComponent(boardId)}/deactivate`, { method: 'POST' });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Board disable failed (HTTP ${response.status}).`);
      if (status) status.textContent = `${data.source}: board disabled; ${data.remaining_boards} board(s) remain in this collector. Changes take effect on the next poll.`;
      await Promise.all([loadDiscoveredBoards(), loadSourceStatusTelemetry()]);
    } catch (error) {
      if (status) status.textContent = error.message || 'Board disable failed.';
      showToast(error.message || 'Board disable failed.', 'error', 7000);
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function activateDiscoveredBoard(boardId, button) {
    if (button) button.disabled = true;
    if ($('boardDiscoveryStatus')) $('boardDiscoveryStatus').textContent = `Activating verified board ${boardId}…`;
    try {
      const response = await authClient.request(`/discovery/boards/${encodeURIComponent(boardId)}/activate`, { method: 'POST' });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Activation failed (HTTP ${response.status}).`);
      if ($('boardDiscoveryStatus')) $('boardDiscoveryStatus').textContent = `${data.provider}: source enabled at ${data.poll_interval_seconds}s. First poll is silent baseline inventory.`;
      await Promise.all([loadDiscoveredBoards(), loadSourceStatusTelemetry()]);
    } catch (error) {
      if ($('boardDiscoveryStatus')) $('boardDiscoveryStatus').textContent = error.message || 'Board activation failed.';
      showToast(error.message || 'Board activation failed.', 'error', 7000);
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function reviewDiscoveredBoard(boardId, reviewStatus) {
    try {
      const response = await authClient.request(`/discovery/boards/${encodeURIComponent(boardId)}/review`, {
        method: 'POST', body: { status: reviewStatus },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Review failed (HTTP ${response.status}).`);
      if ($('boardDiscoveryStatus')) $('boardDiscoveryStatus').textContent = `Board ${boardId} marked ${reviewStatus}. This does not enable polling.`;
      await loadDiscoveredBoards();
    } catch (error) {
      showToast(error.message || 'Could not update board review status.', 'error', 7000);
    }
  }

  function updateTelemetry(discovered, matched, alerts, statusText) {
    if ($('telemetryDiscovered')) $('telemetryDiscovered').textContent = discovered;
    if ($('telemetryMatched')) $('telemetryMatched').textContent = matched;
    if ($('telemetryAlerts')) $('telemetryAlerts').textContent = alerts;
    if ($('connStatusText')) $('connStatusText').textContent = statusText;

    const dot = $('liveDot');
    if (dot) {
      dot.className = statusText.includes('Live') ? 'pulse-dot' : 'pulse-dot dot-warning';
    }
  }

  function populateSourceFilterOptions() {
    const opts = [
      { value: '', label: 'All Sources' },
      ...Object.entries(sourceLabels).map(([value, label]) => ({ value, label })),
    ];
    if (dropdowns.source) {
      const selected = opts.some(opt => opt.value === state.filters.source) ? state.filters.source : '';
      state.filters.source = selected;
      dropdowns.source.setOptions(opts, selected);
    }
  }

  let roleCategoryFilterRequestId = 0;
  async function populateRoleCategoryFilterOptions() {
    if (!dropdowns.roleCategory) return;
    const requestId = ++roleCategoryFilterRequestId;
    try {
      const response = await authClient.request('/profile-taxonomy/options?kind=role&limit=100', { cache: 'no-store' });
      if (!response.ok) throw new Error('Role categories unavailable');
      const data = await response.json();
      if (requestId !== roleCategoryFilterRequestId) return;
      const labels = [...new Set((Array.isArray(data.items) ? data.items : [])
        .map(item => String(item?.label || '').trim())
        .filter(Boolean))];
      const options = labels.map(label => ({ value: label, label }));
      const selected = state.filters.roleCategory.filter(value => labels.includes(value));
      const selectionChanged = selected.length !== state.filters.roleCategory.length;
      state.filters.roleCategory = selected;
      dropdowns.roleCategory.setOptions(options, selected);
      if (selectionChanged) {
        state.feedPage = 1;
        void loadJobsFeed();
      }
    } catch {
      // Keep the built-in filter list usable if the taxonomy endpoint is temporarily unavailable.
    }
  }

  function locationFilterCacheKey() {
    return `${LOCATION_FILTER_CACHE_KEY}_${new URL(API, window.location.origin).origin}`;
  }

  function openLocationFilterCache() {
    if (!window.indexedDB) return Promise.resolve(null);
    if (!locationFilterCacheDbPromise) {
      locationFilterCacheDbPromise = new Promise(resolve => {
        try {
          const request = window.indexedDB.open(LOCATION_FILTER_CACHE_DB, 1);
          request.onupgradeneeded = () => {
            const db = request.result;
            if (!db.objectStoreNames.contains(LOCATION_FILTER_CACHE_STORE)) {
              db.createObjectStore(LOCATION_FILTER_CACHE_STORE, { keyPath: 'scope' });
            }
          };
          request.onsuccess = () => {
            request.result.onversionchange = () => request.result.close();
            resolve(request.result);
          };
          request.onerror = () => resolve(null);
          request.onblocked = () => resolve(null);
        } catch {
          resolve(null);
        }
      });
    }
    return locationFilterCacheDbPromise;
  }

  function locationFilterCacheRequest(request) {
    return new Promise((resolve, reject) => {
      request.onsuccess = () => resolve(request.result || null);
      request.onerror = () => reject(request.error || new Error('Location cache request failed'));
    });
  }

  async function readLocationFilterCache() {
    try {
      const db = await openLocationFilterCache();
      if (!db) return null;
      const record = await locationFilterCacheRequest(
        db.transaction(LOCATION_FILTER_CACHE_STORE, 'readonly')
          .objectStore(LOCATION_FILTER_CACHE_STORE)
          .get(locationFilterCacheKey()),
      );
      return record && Array.isArray(record.locations) && Array.isArray(record.countries) ? record : null;
    } catch {
      return null;
    }
  }

  async function writeLocationFilterCache(record) {
    try {
      const db = await openLocationFilterCache();
      if (!db) return;
      const transaction = db.transaction(LOCATION_FILTER_CACHE_STORE, 'readwrite');
      transaction.objectStore(LOCATION_FILTER_CACHE_STORE).put(record);
      await new Promise((resolve, reject) => {
        transaction.oncomplete = resolve;
        transaction.onerror = () => reject(transaction.error || new Error('Location cache write failed'));
        transaction.onabort = () => reject(transaction.error || new Error('Location cache write aborted'));
      });
    } catch {
      // The in-memory catalog still works for this page when persistent storage is unavailable.
    }
  }

  async function deleteLocationFilterCache() {
    try {
      const db = await openLocationFilterCache();
      if (!db) return;
      const transaction = db.transaction(LOCATION_FILTER_CACHE_STORE, 'readwrite');
      transaction.objectStore(LOCATION_FILTER_CACHE_STORE).delete(locationFilterCacheKey());
    } catch {
      // The next catalog request refreshes the in-memory copy even if storage cannot be cleared.
    }
  }

  function invalidateLocationFilterCache() {
    void deleteLocationFilterCache();
    window.JobBeeperLocationCatalog?.invalidate({ clearPersisted: false });
    try { window.localStorage.setItem(LOCATION_FILTER_CACHE_INVALIDATION_KEY, String(Date.now())); } catch { /* Storage can be disabled. */ }
    locationOptionsRequestController?.abort();
    locationOptionsRequestId += 1;
    locationOptionsLoadedAt = 0;
    locationOptionsLoadPending = false;
    if (dropdowns.location) void populateLocationFilterOptions({ force: true });
  }

  function handleLocationCatalogStorage(event) {
    if (event.key !== LOCATION_FILTER_CACHE_INVALIDATION_KEY) return;
    locationOptionsRequestController?.abort();
    locationOptionsRequestId += 1;
    locationOptionsRequestController = null;
    locationOptionsLoadPending = false;
    locationOptionsLoadedAt = 0;
    void populateLocationFilterOptions({ force: true });
  }

  async function populateLocationFilterOptions({ force = false } = {}) {
    if (!dropdowns.location || locationOptionsLoadPending) return;
    const requestId = ++locationOptionsRequestId;
    locationOptionsLoadPending = true;
    try {
      if (!force && !locationOptionsLoadedAt) {
        const cached = await readLocationFilterCache();
        if (requestId !== locationOptionsRequestId) return;
        if (cached) {
          dropdowns.location.setLocationCatalog(cached.locations, cached.countries);
          dropdowns.location.setValues(state.filters.locations, state.filters.workModes);
          locationOptionsLoadedAt = Number(cached.savedAt) || Date.now();
          window.JobBeeperLocationCatalog?.seed(cached.locations, locationOptionsLoadedAt);
        }
      }
      const cacheIsFresh = locationOptionsLoadedAt > 0
        && Date.now() - locationOptionsLoadedAt < LOCATION_FILTER_CACHE_TTL_MS;
      if (cacheIsFresh && !force) return;
      if (!locationOptionsLoadedAt) dropdowns.location.setLoading(true);
      const controller = new AbortController();
      locationOptionsRequestController = controller;
      const timeout = window.setTimeout(() => controller.abort(), 20_000);
      try {
        const response = await authClient.request('/job-locations?all=true', {
          cache: "no-store",
          signal: controller.signal,
        });
        if (!response.ok) throw new Error("Location options unavailable");
        const data = await response.json();
        if (requestId !== locationOptionsRequestId) return;
        const locations = [...new Set((data.locations || []).filter(Boolean))];
        const countries = [...new Set((data.countries || []).filter(Boolean))];
        const savedAt = Date.now();
        locationOptionsLoadedAt = savedAt;
        dropdowns.location.setLocationCatalog(locations, countries);
        dropdowns.location.setValues(state.filters.locations, state.filters.workModes);
        window.JobBeeperLocationCatalog?.seed(locations, savedAt);
        await writeLocationFilterCache({ scope: locationFilterCacheKey(), locations, countries, savedAt });
      } finally {
        window.clearTimeout(timeout);
      }
    } catch {
      if (requestId === locationOptionsRequestId && !locationOptionsLoadedAt) dropdowns.location.setLoadError();
    } finally {
      if (requestId === locationOptionsRequestId) {
        locationOptionsLoadPending = false;
        locationOptionsRequestController = null;
      }
    }
  }

  // =========================================================================
  // 15. DOM Event Listeners & Hotkey (⌘K / Ctrl+K)
  // =========================================================================
  function bindEventListeners() {
    const searchInp = $('searchInput');
    const searchClear = $('searchClearBtn');

    document.querySelectorAll('input[name="preferredWorkMode"]').forEach(input => {
      input.addEventListener('change', () => {
        if (!input.checked) {
          const containerId = PROFILE_MODE_LOCATION_INPUTS[input.value]?.[0];
          if (input.value === 'On-site' && $('hybridSameAsOnsiteLocations')?.checked) {
            removeOnsiteLocationsFromHybrid(tagInputs[containerId]?.getTags() || []);
          }
          tagInputs[containerId]?.setTags([]);
          if (input.value === 'Hybrid' || input.value === 'On-site') {
            const hybridCopy = $('hybridSameAsOnsiteLocations');
            if (hybridCopy) hybridCopy.checked = false;
            hybridExcludedOnsiteLocations = [];
          }
        }
        updatePreferencesModeScopes();
        if ($('workModeLocationStatus')) $('workModeLocationStatus').textContent = '';
      });
    });
    $('hybridSameAsOnsiteLocations')?.addEventListener('change', event => {
      if (event.currentTarget.checked) {
        hybridExcludedOnsiteLocations = [];
        syncHybridLocationsFromOnsite();
      } else {
        removeOnsiteLocationsFromHybrid(tagInputs.onsiteLocationsTagContainer?.getTags() || []);
        hybridExcludedOnsiteLocations = [];
      }
      updateHybridLocationCopyState();
    });
    document.querySelectorAll('[data-preference-location-mode]').forEach(container => {
      container.addEventListener('tag-input-change', event => {
        const mode = container.dataset.preferenceLocationMode;
        const error = document.querySelector(`[data-mode-location-error="${CSS.escape(mode)}"]`);
        if (error && event.detail?.tags?.length) error.hidden = true;
        if (event.detail?.tags?.length && $('workModeLocationStatus')) $('workModeLocationStatus').textContent = '';
        if (mode === 'On-site') syncHybridLocationsFromOnsite();
        if (mode === 'Hybrid') updateHybridLocationInheritanceFromHybrid();
      });
    });
    document.querySelectorAll('[data-location-worldwide]').forEach(button => {
      button.addEventListener('click', () => {
        const mode = button.dataset.locationWorldwide;
        const containerId = PROFILE_MODE_LOCATION_INPUTS[mode]?.[0];
        tagInputs[containerId]?.setTags([PROFILE_ANYWHERE]);
        const error = document.querySelector(`[data-mode-location-error="${CSS.escape(mode)}"]`);
        if (error) error.hidden = true;
        if ($('workModeLocationStatus')) $('workModeLocationStatus').textContent = '';
      });
    });

    document.querySelectorAll('[data-feed-status]').forEach(button => {
      button.addEventListener('click', () => {
        const status = button.dataset.feedStatus;
        if (!['all', 'matched'].includes(status) || status === state.filters.status) return;
        state.filters.status = status;
        if (state.feedStatusBySection[state.activeSection]) {
          state.feedStatusBySection[state.activeSection] = status;
        }
        state.feedPage = 1;
        syncFeedViewButtons();
        loadJobsFeed();
      });
    });

    for (const [input, filter] of [[searchInp, 'search']]) {
      input?.addEventListener('input', e => {
        const val = e.target.value;
        if (filter === 'search' && searchClear) searchClear.style.display = val ? 'inline-flex' : 'none';
        if (state.filters[filter] === val.trim()) return;
        cancelJobsFeed();
        state.filters[filter] = val.trim();
        state.feedPage = 1;
        setFeedRefreshing(true);
        jobsSearchTimer = setTimeout(loadJobsFeed, 250);
      });
    }

    if (searchClear) {
      searchClear.addEventListener('click', () => {
        if (searchInp) searchInp.value = '';
        searchClear.style.display = 'none';
        state.filters.search = '';
        state.feedPage = 1;
        loadJobsFeed();
      });
    }

    // Keyboard Shortcuts (⌘K / Ctrl+K for search, Escape for inspector)
    document.addEventListener('keydown', e => {
      if ((e.metaKey || e.ctrlKey) && e.key === 'k') {
        e.preventDefault();
        window.showSection('jobsSection');
        if (searchInp) {
          searchInp.focus();
          searchInp.select();
        }
      } else if (e.key === 'Escape') {
        if (state.selectedJobId) {
          closeJobInspector();
        } else if (searchInp && document.activeElement === searchInp) {
          searchInp.blur();
        }
      }
    });

    // Quick Toggles
    const alertableBtn = $('toggleAlertable');
    if (alertableBtn) {
      alertableBtn.addEventListener('click', () => {
        state.filters.alertableOnly = !state.filters.alertableOnly;
        alertableBtn.classList.toggle('active', state.filters.alertableOnly);
        alertableBtn.setAttribute('aria-pressed', String(state.filters.alertableOnly));
        state.feedPage = 1;
        loadJobsFeed();
      });
    }

    // Refresh buttons
    $('refreshFeedBtn')?.addEventListener('click', () => {
      void loadJobsFeed({ refreshSummary: state.activeSection === 'jobsSection' });
    });
    $('refreshSourcesBtn')?.addEventListener('click', () => {
      if (!sourceHealthSaving) void loadSourceStatusTelemetry(true);
      loadOpenSourceTools();
    });
    $('sourceOverviewTable')?.addEventListener('submit', saveSourceHealthSetting);
    $('configureSourcesBtn')?.addEventListener('click', () => revealSourcePanel('preferencesSection', 'sourceSettings'));
    $('sourceSettingsBoardLink')?.addEventListener('click', event => {
      event.preventDefault();
      revealSourcePanel('sourcesSection', 'sourceBoardTools');
    });
    for (const [id, load] of Object.entries(sourceToolLoaders)) {
      $(id)?.addEventListener('toggle', event => {
        if (event.currentTarget.open && state.activeSection === 'sourcesSection') void load();
      });
    }
    if ($('importCompanyWatchManifestBtn')) $('importCompanyWatchManifestBtn').addEventListener('click', (event) => importCompanyWatchManifest(event.currentTarget));
    const hirebaseSourceToggle = document.querySelector('#cfgSourcesWrap input[data-source="hirebase"]');
    if (hirebaseSourceToggle) hirebaseSourceToggle.addEventListener('change', () => {
      if (hirebaseSourceToggle.checked && !window.confirm(
        'Enable the optional Hirebase daily sampler in this environment? It may spend up to 12 job credits per day and 400 per billing period. Every query is estimated first. The source remains disabled until you save configuration.'
      )) {
        hirebaseSourceToggle.checked = false;
      }
    });
    const theirStackApiToggle = document.querySelector('#cfgSourcesWrap input[data-source="theirstack_api"]');
    if (theirStackApiToggle) theirStackApiToggle.addEventListener('change', () => {
      if (theirStackApiToggle.checked && !window.confirm(
        'Enable TheirStack API polling in this environment? Every returned job costs one provider credit. The local hard cap is 8 credits per UTC day and 200 per UTC month; provider usage from outside this app is separate. The source starts only after saving configuration.'
      )) {
        theirStackApiToggle.checked = false;
      }
    });
    document.querySelectorAll('.hirebase-estimate-btn').forEach(button => {
      button.addEventListener('click', () => estimateHirebase(button.dataset.provider, button));
    });
    if ($('boardDiscoveryForm')) $('boardDiscoveryForm').addEventListener('submit', discoverCompanyBoards);
    if ($('globalCandidateForm')) $('globalCandidateForm').addEventListener('submit', importGlobalDiscoveryCandidate);

    // Server-side job feed pagination.
    if ($('previousJobsPageBtn')) $('previousJobsPageBtn').addEventListener('click', () => {
      if (!jobsFeedRequest && !jobsSearchTimer && state.pagination?.has_previous) {
        state.feedPage = Math.max(1, state.feedPage - 1);
        loadJobsFeed();
      }
    });
    if ($('nextJobsPageBtn')) $('nextJobsPageBtn').addEventListener('click', () => {
      if (!jobsFeedRequest && !jobsSearchTimer && state.pagination?.has_next) {
        state.feedPage += 1;
        loadJobsFeed();
      }
    });

    // Inspector close button
    if ($('inspCloseBtn')) $('inspCloseBtn').addEventListener('click', closeJobInspector);

    // Feed delegation for clicks
    const container = $('jobsListContainer');
    if (container) {
      container.addEventListener('click', e => {
        const row = e.target.closest('.opportunity-row');
        const appliedBtn = e.target.closest('.btn-action-applied');
        const applyDirectBtn = e.target.closest('.btn-action-primary');

        if (appliedBtn) {
          e.stopPropagation();
          const jobId = appliedBtn.dataset.jobId;
          const job = state.jobs.find(j => String(j.id) === String(jobId));
          if (job) toggleMarkJobApplied(job);
        } else if (applyDirectBtn) {
          e.stopPropagation();
          const job = state.jobs.find(j => String(j.id) === String(applyDirectBtn.dataset.jobId));
          if (state.filters.status === 'all' && !state.isAdmin && job && window.ApplyPreferences && /^https?:\/\//i.test(job.url)) {
            e.preventDefault();
            window.ApplyPreferences.open({
              job,
              fetchPreferences: async () => {
                const response = await authClient.request('/preferences', { cache: 'no-store' });
                if (!response.ok) throw new Error('Preferences fetch failed');
                return response.json();
              },
              savePreferences: async payload => {
                const response = await authClient.request('/preferences', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
                if (!response.ok) throw new Error('Preferences save failed');
                const data = await response.json();
                state.config = data.preferences;
                populatePreferencesForm();
                void loadJobsFeed();
              },
              onError: message => showToast(message, 'error', 7000),
            });
          }
        } else if (row) {
          showJobInspector(state.jobs.find(job => job.id === row.dataset.jobId));
        }
      });
    }

    // Applied exports
    if ($('exportAppliedJsonBtn')) $('exportAppliedJsonBtn').addEventListener('click', () => exportAppliedData('json'));
    if ($('exportAppliedCsvBtn')) $('exportAppliedCsvBtn').addEventListener('click', () => exportAppliedData('csv'));

    $('taxonomyAdminKind')?.addEventListener('change', () => {
      taxonomyAdminParent = null;
      if ($('taxonomyAdminSearch')) $('taxonomyAdminSearch').value = '';
      void loadTaxonomyAdminItems();
    });
    $('taxonomyAdminSearch')?.addEventListener('input', () => {
      clearTimeout(taxonomyAdminSearchTimer);
      taxonomyAdminSearchTimer = setTimeout(() => void loadTaxonomyAdminItems(), 220);
    });
    $('roleSignalCategory')?.addEventListener('change', () => void loadRoleCategorySignals());
    $('roleSignalRestore')?.addEventListener('click', async event => {
      const button = event.currentTarget;
      const categoryId = $('roleSignalCategory')?.value || '';
      button.disabled = true;
      try {
        await restoreRoleCategoryDefaults(categoryId);
        showToast('Built-in category rules restored. Existing job matches are refreshing.', 'success');
        await loadRoleCategorySignals();
      } catch (error) {
        if ($('roleSignalStatus')) $('roleSignalStatus').textContent = error.message || 'Built-in rules could not be restored.';
      } finally {
        button.disabled = false;
      }
    });
    $('roleSignalAddForm')?.addEventListener('submit', async event => {
      event.preventDefault();
      const categoryId = $('roleSignalCategory')?.value || '';
      const kind = $('roleSignalKind')?.value || 'title';
      const value = $('roleSignalValue')?.value.trim() || '';
      try {
        await addRoleCategorySignal({ category_id: categoryId, kind, value });
        if ($('roleSignalValue')) $('roleSignalValue').value = '';
        showToast('Category criterion saved. Existing job matches are refreshing.', 'success');
        await loadRoleCategorySignals();
      } catch (error) {
        if ($('roleSignalStatus')) $('roleSignalStatus').textContent = error.message || 'Criterion could not be saved.';
      }
    });
    document.querySelector('.taxonomy-role-signal-editor')?.addEventListener('click', async event => {
      const button = event.target.closest('[data-role-signal-delete]');
      if (!button) return;
      button.disabled = true;
      const row = button.closest('[data-role-signal-id]');
      try {
        await deleteRoleCategorySignal(button.dataset.roleSignalDelete, row?.dataset.legacy === 'true');
        showToast('Category criterion removed. Existing job matches are refreshing.', 'success');
        await loadRoleCategorySignals();
      } catch (error) {
        button.disabled = false;
        if ($('roleSignalStatus')) $('roleSignalStatus').textContent = error.message || 'Criterion could not be removed.';
      }
    });
    $('taxonomyRequests')?.addEventListener('input', event => {
      const input = event.target.closest('[data-parent-search]');
      if (!input) return;
      const row = input.closest('[data-request-id]');
      const requestId = row.dataset.requestId;
      taxonomyRequestParents.delete(requestId);
      row.querySelector('.taxonomy-parent-selected')?.remove();
      const timer = taxonomyRequestSearchTimers.get(requestId);
      clearTimeout(timer);
      const requestSequence = (taxonomyRequestSearchSequences.get(requestId) || 0) + 1;
      taxonomyRequestSearchSequences.set(requestId, requestSequence);
      const results = row.querySelector('[data-parent-options]');
      const query = input.value.trim();
      if (!query) {
        results.hidden = true;
        results.replaceChildren();
        row.querySelector('.taxonomy-parent-selected')?.remove();
        return;
      }
      results.hidden = false;
      results.textContent = 'Searching…';
      taxonomyRequestSearchTimers.set(requestId, setTimeout(() => {
        void searchTaxonomyRequestParents(row, query, requestSequence);
      }, 250));
    });
    $('taxonomyRequests')?.addEventListener('click', event => {
      const parentOption = event.target.closest('[data-parent-id]');
      if (parentOption) {
        const row = parentOption.closest('[data-request-id]');
        const requestId = row.dataset.requestId;
        clearTimeout(taxonomyRequestSearchTimers.get(requestId));
        taxonomyRequestSearchSequences.set(requestId, (taxonomyRequestSearchSequences.get(requestId) || 0) + 1);
        const parent = {
          id: parentOption.dataset.parentId,
          level: parentOption.dataset.parentLevel,
          path: parentOption.dataset.parentPath,
        };
        taxonomyRequestParents.set(requestId, parent);
        const input = row.querySelector('[data-parent-search]');
        input.value = parent.path;
        row.querySelector('[data-parent-options]').hidden = true;
        let note = row.querySelector('.taxonomy-parent-selected');
        if (!note) {
          note = document.createElement('small');
          note.className = 'taxonomy-parent-selected';
          row.querySelector('.taxonomy-request-parent').appendChild(note);
        }
        note.textContent = `Selected parent: ${parent.path} (${parent.level})`;
        return;
      }
      const action = event.target.closest('[data-review-action]');
      if (action) void reviewTaxonomyRequest(action.closest('[data-request-id]'), action.dataset.reviewAction);
    });
    document.addEventListener('pointerdown', event => {
      document.querySelectorAll('#taxonomyRequests [data-request-id]').forEach(row => {
        if (row.querySelector('.taxonomy-request-parent')?.contains(event.target)) return;
        const requestId = row.dataset.requestId;
        clearTimeout(taxonomyRequestSearchTimers.get(requestId));
        taxonomyRequestSearchSequences.set(requestId, (taxonomyRequestSearchSequences.get(requestId) || 0) + 1);
        const menu = row.querySelector('[data-parent-options]');
        if (menu) menu.hidden = true;
      });
    }, true);
    $('taxonomyFlatAddForm')?.addEventListener('submit', async event => {
      event.preventDefault();
      const kind = $('taxonomyAdminKind')?.value || 'role';
      const input = $('taxonomyFlatLabel');
      try {
        await submitTaxonomyAdminItem(kind, input?.value || '');
        if (input) input.value = '';
        showToast(`${kind === 'role' ? 'Role' : 'Skill'} added to the shared catalog.`, 'success');
        await loadTaxonomyAdminItems();
        if (kind === 'role') {
          void populateRoleCategoryFilterOptions();
          void loadRoleCategorySignals();
        }
      } catch (error) {
        if ($('taxonomyAdminStatus')) $('taxonomyAdminStatus').textContent = error.message;
      }
    });
    $('taxonomyLocationAddForm')?.addEventListener('submit', async event => {
      event.preventDefault();
      const input = $('taxonomyLocationLabel');
      try {
        await submitTaxonomyAdminItem('location', input?.value || '', taxonomyAdminParent?.id || null);
        if (input) input.value = '';
        showToast('Location added to the shared hierarchy.', 'success');
        await loadTaxonomyAdminItems();
      } catch (error) {
        if ($('taxonomyAdminStatus')) $('taxonomyAdminStatus').textContent = error.message;
      }
    });
    $('taxonomyLocationParentClear')?.addEventListener('click', () => {
      taxonomyAdminParent = null;
      void loadTaxonomyAdminItems();
    });
    $('taxonomyAdminItems')?.addEventListener('click', async event => {
      const button = event.target.closest('[data-tax-action]');
      if (!button) return;
      const itemId = button.dataset.itemId;
      const row = button.closest('.taxonomy-admin-row');
      const action = button.dataset.taxAction;
      const kind = $('taxonomyAdminKind')?.value || 'role';
      try {
        if (action === 'parent') {
          taxonomyAdminParent = {
            id: itemId, level: button.dataset.parentLevel,
            label: button.dataset.parentLabel, path: button.dataset.parentPath,
          };
          if ($('taxonomyAdminSearch')) $('taxonomyAdminSearch').value = '';
        } else if (action === 'save') {
          const label = row?.querySelector('.taxonomy-admin-label')?.value || '';
          await patchTaxonomyAdminItem(itemId, { label });
          showToast('Catalog label updated.', 'success');
        } else if (action === 'toggle') {
          await patchTaxonomyAdminItem(itemId, { enabled: button.dataset.enabled === 'true' });
          if (button.dataset.enabled === 'false' && taxonomyAdminParent?.id === itemId) taxonomyAdminParent = null;
          showToast(button.dataset.enabled === 'true' ? 'Catalog item enabled.' : 'Catalog item disabled.', 'success');
        }
        await loadTaxonomyAdminItems();
        if (kind === 'role' && action !== 'parent') {
          void populateRoleCategoryFilterOptions();
          void loadRoleCategorySignals();
        }
      } catch (error) {
        if ($('taxonomyAdminStatus')) $('taxonomyAdminStatus').textContent = error.message;
      }
    });

    // Preferences save button
    if ($('savePreferencesBtn')) $('savePreferencesBtn').addEventListener('click', savePreferences);
    if ($('parseResumeBtn')) $('parseResumeBtn').addEventListener('click', parseResumeForSuggestions);
    $('careerResumeParseBtn')?.addEventListener('click', () => parseCareerProfileSource('resume'));
    $('careerLinkedInParseBtn')?.addEventListener('click', () => parseCareerProfileSource('linkedin'));
    $('careerEvidenceConsent')?.addEventListener('change', renderCareerEvidencePreview);
    document.querySelectorAll('[data-career-save-source]').forEach(button => {
      button.addEventListener('click', () => saveCareerProfileSource(button.dataset.careerSaveSource));
    });
    $('clearCareerEvidenceBtn')?.addEventListener('click', clearCareerEvidence);
    $('linkedinPreferencesParse')?.addEventListener('click', parseLinkedinPreferences);
    $('linkedinPreferencesApply')?.addEventListener('click', applyLinkedinPreferences);
    $('linkedinPreferencesHelp')?.addEventListener('click', async event => {
      if (typeof window.JobBeeperOnboarding?.openLinkedInGuide === 'function') {
        try {
          await activateOnboardingStylesheet();
          window.JobBeeperOnboarding.openLinkedInGuide(event.currentTarget);
        } catch (_error) {
          if ($('linkedinPreferencesStatus')) $('linkedinPreferencesStatus').textContent = 'LinkedIn export instructions are temporarily unavailable.';
        }
      } else if ($('linkedinPreferencesStatus')) {
        $('linkedinPreferencesStatus').textContent = 'LinkedIn export instructions are temporarily unavailable.';
      }
    });
    $('linkedinPreferencesFile')?.addEventListener('change', () => {
      linkedinPreferencesRequest++;
      resetLinkedinPreferencesReview();
      if ($('linkedinPreferencesStatus')) $('linkedinPreferencesStatus').textContent = '';
    });
    if ($('createTelegramLinkBtn')) $('createTelegramLinkBtn').addEventListener('click', createTelegramLink);
    if ($('telegramNotificationsEnabled')) $('telegramNotificationsEnabled').addEventListener('change', updateTelegramNotificationSetting);
    if ($('refreshTelegramStatusBtn')) $('refreshTelegramStatusBtn').addEventListener('click', loadTelegramStatus);
    if ($('disconnectTelegramBtn')) $('disconnectTelegramBtn').addEventListener('click', disconnectTelegram);
    if ($('connectGoogleAlertsGmailBtn')) $('connectGoogleAlertsGmailBtn').addEventListener('click', connectGoogleAlertsGmail);
    if ($('googleAlertsGmailDataUseConsent')) $('googleAlertsGmailDataUseConsent').addEventListener('change', () => {
      const button = $('connectGoogleAlertsGmailBtn');
      if (button) button.disabled = !$('googleAlertsGmailDataUseConsent').checked;
    });
    if ($('refreshGoogleAlertsGmailBtn')) $('refreshGoogleAlertsGmailBtn').addEventListener('click', loadGoogleAlertsGmailStatus);
    if ($('disconnectGoogleAlertsGmailBtn')) $('disconnectGoogleAlertsGmailBtn').addEventListener('click', disconnectGoogleAlertsGmail);
    if ($('pauseGoogleAlertsBackfillBtn')) $('pauseGoogleAlertsBackfillBtn').addEventListener('click', () => updateGoogleAlertsGmailBackfill('pause'));
    if ($('resumeGoogleAlertsBackfillBtn')) $('resumeGoogleAlertsBackfillBtn').addEventListener('click', () => updateGoogleAlertsGmailBackfill('resume'));
    if ($('retryGoogleAlertsBackfillBtn')) $('retryGoogleAlertsBackfillBtn').addEventListener('click', () => updateGoogleAlertsGmailBackfill('retry'));


  }

  // =========================================================================
  // 16. Initialize Filter Dropdowns
  // =========================================================================
  function initFilterDropdowns() {
    dropdowns.source = new CustomDropdown({
      container: 'sourceFilterMount',
      id: 'sourceFilter',
      ariaLabel: 'Filter by source',
      options: [{ value: '', label: 'All Sources' }],
      value: state.filters.source,
      onChange: (val) => {
        state.filters.source = val;
        state.feedPage = 1;
        loadJobsFeed();
      },
    });

    dropdowns.roleCategory = new CustomDropdown({
      container: 'roleCategoryFilterMount',
      id: 'roleCategoryFilter',
      ariaLabel: 'Filter by role category',
      multiple: true,
      searchable: true,
      options: [
        ...['Backend', 'Frontend', 'Full Stack', 'Mobile', 'Engineering', 'Data & AI', 'DevOps & SRE', 'QA & Testing', 'Security', 'Product', 'Design', 'Sales', 'Marketing', 'Customer Success', 'Business & Finance', 'Operations', 'HR & Recruiting', 'Support', 'Research', 'Other'].map(value => ({ value, label: value })),
      ],
      value: state.filters.roleCategory,
      onChange: value => {
        state.filters.roleCategory = value;
        state.feedPage = 1;
        renderActiveFiltersBar();
        scheduleJobsFeed();
      },
    });

    dropdowns.experienceBand = new CustomDropdown({
      container: 'experienceBandFilterMount',
      id: 'experienceBandFilter',
      ariaLabel: 'Filter by required experience',
      options: [
        { value: '', label: 'Any experience' },
        { value: 'entry', label: 'Entry level · 0 to <1 yrs' },
        { value: 'junior', label: 'Junior · 1 to <3 yrs' },
        { value: 'mid', label: 'Mid level · 3 to <6 yrs' },
        { value: 'senior', label: 'Senior · 6+ yrs' },
        { value: 'unknown', label: 'Not specified' },
      ],
      value: state.filters.experienceBand,
      onChange: value => {
        state.filters.experienceBand = value;
        state.feedPage = 1;
        loadJobsFeed();
      },
    });

    dropdowns.location = new LocationWorkModeDropdown({
      container: 'locationFilterMount',
      id: 'locationFilter',
      ariaLabel: 'Filter by location and work mode',
      onChange: (locations, workModes) => {
        state.filters.locations = locations;
        state.filters.workModes = workModes;
        state.feedPage = 1;
        renderActiveFiltersBar();
        scheduleJobsFeed();
      },
      onOpen: () => {
        if (!locationOptionsLoadPending && (!locationOptionsLoadedAt
          || Date.now() - locationOptionsLoadedAt >= LOCATION_FILTER_CACHE_TTL_MS)) {
          void populateLocationFilterOptions();
        }
      },
    });
    window.addEventListener('storage', handleLocationCatalogStorage);

    dropdowns.score = new CustomDropdown({
      container: 'scoreFilterMount',
      id: 'scoreFilter',
      ariaLabel: 'Filter by match score',
      options: [
        { value: '0', label: 'All Matches' },
        { value: '90', label: '90%+ (High Priority)' },
        { value: '70', label: '70%+ (Strong Match)' },
        { value: '55', label: '55%+ (Threshold)' },
      ],
      value: String(state.filters.minScore),
      onChange: (val) => {
        state.filters.minScore = Number(val);
        state.feedPage = 1;
        loadJobsFeed();
      },
    });

    dropdowns.age = new CustomDropdown({
      container: 'ageFilterMount',
      id: 'ageFilter',
      ariaLabel: 'Filter by freshness',
      options: [
        { value: '72', label: 'Last 72 hours' },
        { value: '24', label: 'Last 24 hours' },
        { value: '6', label: 'Last 6 hours' },
        { value: '1', label: 'Last hour' },
        { value: '0', label: 'All time' },
      ],
      value: String(state.filters.maxAge),
      onChange: (val) => {
        state.filters.maxAge = Number(val);
        state.feedPage = 1;
        loadJobsFeed();
      },
    });

    dropdowns.sort = new CustomDropdown({
      container: 'sortFilterMount',
      id: 'sortFilter',
      ariaLabel: 'Sort order',
      options: [
        { value: 'newest', label: 'Newest First' },
        { value: 'match', label: 'Highest Match' },
        { value: 'company', label: 'Company (A-Z)' },
      ],
      value: state.filters.sort,
      onChange: (val) => {
        state.filters.sort = val;
        state.feedPage = 1;
        loadJobsFeed();
      },
    });
  }

  // =========================================================================
  // 17. Authentication Gate & Main Application Lifecycle
  // =========================================================================
  let workspaceInitialized = false;
  let onboardingController = null;
  let onboardingInitializationPending = false;
  let authMode = 'login';
  let pendingPasswordResetToken = '';
  let pendingTwoFactorBackupCodes = [];
  let clerkEnabled = false;
  let clerkMounted = false;
  let authInitializationComplete = false;

  function activateOnboardingStylesheet() {
    const stylesheet = $('onboardingStylesheet');
    if (!stylesheet || stylesheet.media === 'all') return Promise.resolve();
    return new Promise((resolve, reject) => {
      const onLoad = () => {
        stylesheet.media = 'all';
        resolve();
      };
      if (stylesheet.sheet) {
        onLoad();
        return;
      }
      stylesheet.addEventListener('load', onLoad, { once: true });
      stylesheet.addEventListener('error', () => reject(new Error('Profile setup styles could not be loaded.')), { once: true });
      stylesheet.media = 'all';
      if (stylesheet.sheet) onLoad();
    });
  }

  function loadScript(src, attributes = {}) {
    return new Promise((resolve, reject) => {
      const script = document.createElement('script');
      script.src = src;
      const { async = true, ...scriptAttributes } = attributes;
      script.async = Boolean(async);
      Object.entries(scriptAttributes).forEach(([key, value]) => script.setAttribute(key, value));
      script.onload = resolve;
      script.onerror = () => reject(new Error('Clerk sign-in could not be loaded.'));
      document.head.append(script);
    });
  }

  async function initializeClerk() {
    try {
      let config = window.JobBeeperClerkConfigPromise
        ? await window.JobBeeperClerkConfigPromise
        : null;
      if (!config) {
        const response = await authClient.request('/auth/clerk/config', { cache: 'no-store' });
        if (!response.ok) return;
        config = await response.json();
      }
      if (!config.enabled || !config.publishable_key || !config.frontend_api) return;
      clerkEnabled = true;
      const domain = String(config.frontend_api).replace(/[^a-zA-Z0-9.:-]/g, '');
      // Both bundles can download together. async=false preserves insertion-order
      // execution so ClerkUI is defined before clerk-js initializes.
      await Promise.all([
        loadScript(`https://${domain}/npm/@clerk/ui@1/dist/ui.browser.js`, { async: false }),
        loadScript(`https://${domain}/npm/@clerk/clerk-js@6/dist/clerk.browser.js`, {
          async: false,
          'data-clerk-publishable-key': config.publishable_key,
        }),
      ]);
      if (!window.Clerk?.load) throw new Error('Clerk sign-in is unavailable.');
      await window.Clerk.load({ ui: { ClerkUI: window.__internal_ClerkUICtor } });
      authClient.setTokenProvider(async () => window.Clerk.session?.getToken() || null);
      if (new URLSearchParams(window.location.search).has('__clerk_db_jwt')
        || new URLSearchParams(window.location.search).has('__clerk_handshake')) {
        setPortalRoute(history.state?.route || 'jobs');
      }
      // Do not mount Clerk's SignIn component for an existing Clerk session.
      // Clerk intentionally refuses to render SignIn while a session is active;
      // authenticate against our API and continue directly into the workspace.
      if (!window.Clerk.session && !clerkMounted && $('clerkSignInMount')) {
        window.Clerk.mountSignIn($('clerkSignInMount'), {
          forceRedirectUrl: '/',
          signInForceRedirectUrl: '/',
          signUpForceRedirectUrl: '/',
          appearance: {
            variables: {
              // Resolve against the active app theme so Clerk remains readable
              // when a user switches between light and dark appearance.
              colorBackground: 'var(--bg-surface)',
              colorForeground: 'var(--text-primary)',
              colorMutedForeground: 'var(--text-muted)',
              colorBorder: 'var(--divider-default)',
              colorInput: 'var(--bg-canvas)',
              colorInputForeground: 'var(--text-primary)',
              colorPrimary: 'var(--accent-primary)',
              colorPrimaryForeground: '#ffffff',
              colorMuted: 'var(--bg-elevated)',
              colorNeutral: 'var(--text-muted)',
            },
          },
        });
        clerkMounted = true;
      }
      window.Clerk.addListener(({ session }) => {
        authClient.setTokenProvider(async () => session?.getToken() || null);
        if (!authInitializationComplete) return;
        if (session && !workspaceInitialized && !onboardingController && !onboardingInitializationPending) {
          void refreshAuthentication();
        }
        else if (!session && workspaceInitialized && !signingOut) window.location.reload();
      });
    } catch (error) {
      clerkEnabled = false;
      showUnavailablePanel(error.message || 'Clerk sign-in is temporarily unavailable.');
    }
  }

  function setAuthPanel(panelId) {
    [
      'authLoadingPanel', 'authLoginPanel', 'authUserPanel', 'authUnavailablePanel',
      'authClerkPanel', 'authPasswordResetRequestPanel', 'authPasswordResetConfirmPanel',
      'authTwoFactorPanel',
    ].forEach(id => {
      const panel = $(id);
      if (panel) panel.hidden = id !== panelId;
    });
    const authCard = document.querySelector('.auth-card');
    if (authCard) authCard.classList.toggle('auth-card-clerk', panelId === 'authClerkPanel');
    document.body.classList.remove('auth-ready');
  }

  function showLoginPanel(message = '') {
    // Production Clerk requires an owned, DNS-verified domain. Until one is
    // configured, keep the existing first-party password flow available.
    setAuthPanel(clerkEnabled ? 'authClerkPanel' : 'authLoginPanel');
    if (clerkEnabled && $('clerkAuthStatus')) $('clerkAuthStatus').textContent = message;
    if (!clerkEnabled && message && $('authStatusMsg')) $('authStatusMsg').textContent = message;
  }

  function setAuthMode(mode) {
    authMode = mode === 'signup' ? 'signup' : 'login';
    const signup = authMode === 'signup';
    const name = $('authName');
    const nameLabel = $('authNameLabel');
    const title = $('authGateTitle');
    const submit = $('authLoginBtn');
    const password = $('authPassword');
    const forgotPassword = $('forgotPasswordBtn');
    const authModeToggle = $('authModeToggle');
    if (name) { name.hidden = !signup; name.required = signup; }
    if (nameLabel) nameLabel.hidden = !signup;
    if (title) title.innerHTML = signup
      ? 'Create your <em class="brand-word">Break-up</em> account'
      : 'Sign in to <em class="brand-word">Break-up</em>';
    if (submit) submit.textContent = signup ? 'Create account' : 'Sign in';
    if (password) { password.minLength = signup ? 12 : 5; password.autocomplete = signup ? 'new-password' : 'current-password'; }
    if (forgotPassword) forgotPassword.hidden = signup;
    if (authModeToggle) {
      authModeToggle.textContent = signup ? 'Already have an account? Sign in' : 'Create an account';
      authModeToggle.setAttribute('aria-pressed', String(signup));
    }
    if ($('authStatusMsg')) $('authStatusMsg').textContent = '';
  }

  function showUserPanel(user) {
    setAuthPanel('authUserPanel');
    if ($('authUserEmail')) $('authUserEmail').textContent = user.email;
  }

  function showTwoFactorPanel(methods = []) {
    setAuthPanel('authTwoFactorPanel');
    const available = Array.isArray(methods) ? methods : [];
    const methodSelect = $('authTwoFactorMethod');
    if (methodSelect) {
      const hasTotp = available.includes('totp');
      methodSelect.disabled = !hasTotp;
      if (!hasTotp && $('authTwoFactorStatus')) {
        $('authTwoFactorStatus').textContent = 'No supported verification method is available for this account.';
      }
    }
    if ($('authTwoFactorCode')) $('authTwoFactorCode').value = '';
    if (available.includes('totp') && $('authTwoFactorStatus')) $('authTwoFactorStatus').textContent = '';
    $('authTwoFactorCode')?.focus();
  }

  async function refreshTwoFactorPanel() {
    const panel = $('accountSecurityPanel');
    if (!panel) return;
    try {
      const response = await authClient.request('/auth/better/get-session', { cache: 'no-store' });
      if (!response.ok) { panel.hidden = true; return; }
      const payload = await response.json().catch(() => ({}));
      const user = payload.user;
      if (!user?.id || user.email !== $('accountEmail')?.textContent) { panel.hidden = true; return; }
      panel.hidden = false;
      const enabled = Boolean(user.twoFactorEnabled);
      $('accountTwoFactorStatus').textContent = enabled
        ? 'Two-step verification is enabled for this account.'
        : 'Two-step verification is not enabled.';
      $('enableTwoFactorBtn').hidden = enabled;
      $('disableTwoFactorBtn').hidden = !enabled;
      $('accountTwoFactorEnrollment').hidden = true;
      if (!enabled) $('accountTwoFactorPassword').value = '';
    } catch (_error) {
      panel.hidden = true;
    }
  }

  async function completeTwoFactorSignIn() {
    const code = $('authTwoFactorCode')?.value.trim() || '';
    const method = $('authTwoFactorMethod')?.value || 'totp';
    const button = $('authTwoFactorBtn');
    const status = $('authTwoFactorStatus');
    if (!code) { status.textContent = 'Enter your verification code.'; return; }
    button.disabled = true;
    status.textContent = 'Verifying…';
    try {
      const endpoint = method === 'backup' ? 'verify-backup-code' : 'verify-totp';
      const response = await authClient.request(`/auth/better/two-factor/${endpoint}`, {
        method: 'POST', body: { code, trustDevice: false },
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.message || result.detail || 'That code could not be verified. Try again.');
      const sessionResponse = await authClient.currentUser();
      const session = await sessionResponse.json().catch(() => ({}));
      const user = session.user;
      if (!sessionResponse.ok || !user || user.role !== 'user') {
        await authClient.logout().catch(() => {});
        showLoginPanel('Invalid email or password.');
        return;
      }
      showUserPanel(user);
      void initializeWorkspace(user, false, session.onboarding || null).catch(() => {
        if (!workspaceInitialized) showUnavailablePanel('Signed in, but the workspace could not be initialized. Refresh and try again.');
      });
      void refreshTwoFactorPanel();
    } catch (error) {
      status.textContent = error?.message || 'Verification failed. Try again.';
      $('authTwoFactorCode')?.select();
    } finally {
      button.disabled = false;
    }
  }

  function bindAccountTwoFactor() {
    $('enableTwoFactorBtn')?.addEventListener('click', async () => {
      const password = $('accountTwoFactorPassword')?.value || '';
      const status = $('accountTwoFactorStatus');
      if (!password) { status.textContent = 'Enter your current password first.'; return; }
      const button = $('enableTwoFactorBtn');
      button.disabled = true;
      status.textContent = 'Preparing authenticator setup…';
      try {
        const response = await authClient.request('/auth/better/two-factor/enable', {
          method: 'POST', body: { password, method: 'totp' },
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(payload.message || payload.detail || 'Could not start authenticator setup.');
        pendingTwoFactorBackupCodes = Array.isArray(payload.backupCodes) ? payload.backupCodes : [];
        $('accountTwoFactorUri').textContent = payload.totpURI || '';
        try {
          $('accountTwoFactorSecretKey').textContent = new URL(payload.totpURI).searchParams.get('secret') || '';
        } catch (_error) {
          $('accountTwoFactorSecretKey').textContent = '';
        }
        $('accountTwoFactorBackupCodeList').textContent = pendingTwoFactorBackupCodes.join('\n');
        $('accountTwoFactorBackupCodes').hidden = pendingTwoFactorBackupCodes.length === 0;
        $('accountTwoFactorEnrollment').hidden = false;
        $('accountTwoFactorCode').value = '';
        status.textContent = 'Authenticator setup started. Save the backup codes and confirm with a current code.';
        $('accountTwoFactorCode').focus();
      } catch (error) {
        status.textContent = error?.message || 'Could not start authenticator setup.';
      } finally {
        button.disabled = false;
      }
    });
    $('confirmTwoFactorBtn')?.addEventListener('click', async () => {
      const code = $('accountTwoFactorCode')?.value.trim() || '';
      const status = $('accountTwoFactorStatus');
      if (!code) { status.textContent = 'Enter the current code from your authenticator app.'; return; }
      const button = $('confirmTwoFactorBtn');
      button.disabled = true;
      try {
        const response = await authClient.request('/auth/better/two-factor/verify-totp', {
          method: 'POST', body: { code, trustDevice: false },
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(payload.message || payload.detail || 'That code could not be verified.');
        status.textContent = 'Two-step verification is enabled. Save your backup codes before leaving this page.';
        $('accountTwoFactorPassword').value = '';
        $('accountTwoFactorCode').value = '';
        $('accountTwoFactorEnrollment').hidden = true;
        $('enableTwoFactorBtn').hidden = true;
        $('disableTwoFactorBtn').hidden = false;
      } catch (error) {
        status.textContent = error?.message || 'That code could not be verified.';
      } finally {
        button.disabled = false;
      }
    });
    $('disableTwoFactorBtn')?.addEventListener('click', async () => {
      const password = $('accountTwoFactorPassword')?.value || '';
      const status = $('accountTwoFactorStatus');
      if (!password) { status.textContent = 'Enter your current password to disable two-step verification.'; return; }
      const button = $('disableTwoFactorBtn');
      button.disabled = true;
      try {
        const response = await authClient.request('/auth/better/two-factor/disable', {
          method: 'POST', body: { password },
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(payload.message || payload.detail || 'Could not disable two-step verification.');
        status.textContent = 'Two-step verification is disabled.';
        $('accountTwoFactorPassword').value = '';
        $('disableTwoFactorBtn').hidden = true;
        $('enableTwoFactorBtn').hidden = false;
        pendingTwoFactorBackupCodes = [];
      } catch (error) {
        status.textContent = error?.message || 'Could not disable two-step verification.';
      } finally {
        button.disabled = false;
      }
    });
    $('copyTwoFactorBackupCodesBtn')?.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(pendingTwoFactorBackupCodes.join('\n'));
        $('accountTwoFactorStatus').textContent = 'Backup codes copied.';
      } catch (_error) {
        $('accountTwoFactorStatus').textContent = 'Copy was blocked. Select and copy the backup codes above.';
      }
    });
  }

  function splitUserTags(value) {
    return String(value || '').split(/[\n,;]+/)
      .map(item => item.trim()).filter(Boolean)
      .filter((item, index, all) => all.findIndex(other => other.toLowerCase() === item.toLowerCase()) === index);
  }

  function safeExternalJobUrl(value) {
    try {
      const url = new URL(String(value || ''), window.location.origin);
      return ['http:', 'https:'].includes(url.protocol) ? url.href : '';
    } catch (_error) {
      return '';
    }
  }



  function showUnavailablePanel(message = '') {
    setAuthPanel('authUnavailablePanel');
    if ($('authUnavailableMsg')) $('authUnavailableMsg').textContent = message || 'The authentication service could not be reached. No job data has been loaded.';
  }

  async function initializeWorkspace(user, skipOnboarding = false, initialSetup = null) {
    if (workspaceInitialized) return;
    if (user?.role === 'user' && !skipOnboarding) {
      // Clerk can emit session/token updates while onboarding is open. A second
      // setup check must not destroy and remount the wizard: that clears the
      // browser's file input while an upload may still be parsing.
      if (onboardingController || onboardingInitializationPending) return;
      onboardingInitializationPending = true;
      const gate = $('onboardingGate');
      const root = $('onboardingRoot');
      try {
        let setup = initialSetup;
        if (!setup) {
          const response = await authClient.request('/onboarding', { cache: 'no-store' });
          setup = response.ok ? await response.json() : null;
          if (!response.ok) throw new Error('Profile setup could not be checked. Refresh and try again.');
        }
        if (setup?.required) {
          await activateOnboardingStylesheet();
          if (!window.JobBeeperOnboarding || !root || !gate) throw new Error('Profile setup is unavailable. Refresh and try again.');
          gate.hidden = false;
          document.body.classList.add('auth-ready', 'onboarding-required');
          document.documentElement.classList.add('onboarding-required');
          onboardingController?.destroy();
          onboardingController = window.JobBeeperOnboarding.mount({
            root,
            client: authClient,
            user: { ...user, profile: setup.profile || {} },
            onCancel: async () => {
              const response = await authClient.logout();
              if (!response.ok && response.status !== 401) {
                throw new Error('Could not cancel setup. Please try again.');
              }
              if (window.Clerk?.session) await window.Clerk.signOut();
              onboardingController?.destroy();
              onboardingController = null;
              gate.hidden = true;
              document.body.classList.remove('onboarding-required');
              document.documentElement.classList.remove('onboarding-required');
              setAuthMode('login');
              showLoginPanel();
            },
            onComplete: async () => {
              onboardingController?.destroy();
              onboardingController = null;
              gate.hidden = true;
              document.body.classList.remove('onboarding-required');
              document.documentElement.classList.remove('onboarding-required');
              await initializeWorkspace(user, true);
            },
          });
          return;
        }
      } catch (error) {
        if (gate && root) {
          gate.hidden = false;
          root.replaceChildren();
          const panel = document.createElement('div');
          panel.className = 'jb-onboarding';
          const heading = document.createElement('h1');
          heading.textContent = 'Profile setup unavailable';
          const message = document.createElement('p');
          message.textContent = error.message || 'Refresh and try again.';
          const retry = document.createElement('button');
          retry.className = 'btn-pill btn-pill-secondary';
          retry.type = 'button';
          retry.textContent = 'Try again';
          retry.addEventListener('click', () => window.location.reload());
          panel.append(heading, message, retry);
          root.append(panel);
          document.body.classList.add('auth-ready', 'onboarding-required');
          document.documentElement.classList.add('onboarding-required');
          return;
        }
        throw error;
      } finally {
        onboardingInitializationPending = false;
      }
    }
    if ($('onboardingGate')) $('onboardingGate').hidden = true;
    document.body.classList.remove('onboarding-required');
    document.documentElement.classList.remove('onboarding-required');
    workspaceInitialized = true;
    state.currentUser = user;
    void refreshTwoFactorPanel();
    state.isAdmin = user?.role === 'admin';
    syncFeedViewButtons();
    document.body.classList.add('auth-ready');
    document.body.classList.remove('user-ready');
    // Start the shared feed as soon as authentication and onboarding are done.
    // The remaining workspace setup is synchronous UI wiring; a failure there
    // must not leave a newly onboarded member staring at the static zero-job placeholder.
    void loadJobsFeed();
    const userWorkspace = $('userWorkspace');
    if (userWorkspace) userWorkspace.hidden = true;
    if ($('accountEmail')) $('accountEmail').textContent = user?.email || '—';
    if ($('accountRole')) $('accountRole').textContent = state.isAdmin ? 'Administrator' : 'Member';
    document.querySelectorAll(
      '.admin-only-setting, .admin-only-navigation, .admin-only-section'
    ).forEach(el => { el.hidden = !state.isAdmin; });
    if ($('preferencesSubtitle')) $('preferencesSubtitle').textContent = state.isAdmin
      ? 'Candidate profile and global matching, source, and notification settings.'
      : 'Your personal roles, skills, work modes, and per-mode locations. Changes affect matching and alerts.';
    const saveButton = $('savePreferencesBtn');
    if (saveButton) saveButton.textContent = state.isAdmin ? 'Save Preferences to V2' : 'Save My Preferences';

    setupNavigation();
    initFilterDropdowns();
    void populateLocationFilterOptions();
    populateSourceFilterOptions();
    void populateRoleCategoryFilterOptions();

    document.querySelectorAll('.user-only-setting').forEach(el => { el.hidden = state.isAdmin; });
    initTagInput('rolesTagContainer', 'rolesInput', [], { catalogOnly: true, roleTitleHelp: !state.isAdmin });
    initTagInput('locationsTagContainer', 'locationsInput', [], { catalogOnly: true });
    initTagInput('skillsTagContainer', 'skillsInput', [], { catalogOnly: true });
    for (const [containerId, inputId] of Object.values(PROFILE_MODE_LOCATION_INPUTS)) {
      initTagInput(containerId, inputId, [], { catalogOnly: true });
    }
    initTagInput('excludeTitlesTagContainer', 'excludeTitlesInput');
    initTagInput('excludeRolesTagContainer', 'excludeRolesInput');
    initTaxonomyAutocomplete('rolesInput', 'role', 'rolesTagContainer');
    initTaxonomyAutocomplete('skillsInput', 'skill', 'skillsTagContainer');
    initTaxonomyAutocomplete('locationsInput', 'location', 'locationsTagContainer');
    for (const [containerId, inputId] of Object.values(PROFILE_MODE_LOCATION_INPUTS)) {
      initTaxonomyAutocomplete(inputId, 'location', containerId);
    }

    bindEventListeners();
    handlePortalRoute();
    void loadConfig();
    appliedJobsReady = loadAppliedJobs().then(() => {
      if (state.pagination) renderFeed();
      if (state.activeSection === 'appliedSection') renderAppliedTable();
      const selected = state.jobs.find(job => job.id === state.selectedJobId);
      if (selected) updateInspectorAppliedButton(selected);
    }).catch(error => {
      showToast(error.message || 'Application tracking is temporarily unavailable.', 'error', 7000);
    });
    if (state.isAdmin) {
      const gmailResult = startupParams.get('gmail_connect');
      if (gmailResult === 'connected') showToast('Personal Gmail connected. Initial sync will start automatically.', 'success');
      else if (gmailResult === 'failed') showToast('Personal Gmail connection failed. Check the owner account, callback configuration and server logs.', 'error', 7000);
      else if (gmailResult === 'cancelled') showToast('Personal Gmail connection was cancelled.', 'info');
      void loadGoogleAlertsGmailStatus();
    }

    const refreshFeedIfVisible = () => {
      if (!['jobsSection', 'hiringPostsSection'].includes(state.activeSection)
          || document.visibilityState !== 'visible' || jobsFeedRequest || jobsSearchTimer) return;
      void loadJobsFeed({ refreshSummary: state.activeSection === 'jobsSection' });
    };
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') refreshFeedIfVisible();
    });
    setInterval(refreshFeedIfVisible, 60000);
    setInterval(() => {
      if (document.visibilityState !== 'visible') return;
      void loadSourceStatusTelemetry();
      if (state.isAdmin) void loadGoogleAlertsGmailStatus();
    }, 30000);
    await loadTelegramStatus();
  }

  async function refreshAuthentication() {
    const result = await authClient.bootstrap({
      onAdmin: user => {
        document.body.classList.add('auth-ready');
        if ($('accountEmail')) $('accountEmail').textContent = user.email;
        if ($('accountRole')) $('accountRole').textContent = user.role;
      },
      onUser: showUserPanel,
      onLogin: () => showLoginPanel(),
      onError: showUnavailablePanel,
    });

    if (pendingPasswordResetToken) {
      setAuthPanel('authPasswordResetConfirmPanel');
      return result;
    }

    if (startupParams.has('forgot-password') && result.access === 'login') {
      $('resetEmail').value = startupParams.get('email') || '';
      setAuthPanel('authPasswordResetRequestPanel');
      return result;
    }

    if (result.access === 'admin' || result.access === 'user') await initializeWorkspace(result.user);
    return result;
  }

  async function signOut() {
    const buttons = [$('headerLogoutBtn'), $('accountLogoutBtn'), $('authUserLogoutBtn')].filter(Boolean);
    buttons.forEach(button => { button.disabled = true; });
    signingOut = true;
    cancelJobsFeed();
    dailySummaryRequest?.abort();
    let signedOut = false;
    try {
      const response = await authClient.logout();
      if (!response.ok && response.status !== 401) {
        showToast('Could not sign out. Please try again.', 'error');
        return;
      }
      signedOut = true;
      if (window.Clerk?.session) {
        // The local session is already revoked. Let Clerk clear its own session,
        // but never let a stalled third-party request prevent leaving the app.
        const clerkSignOut = Promise.resolve()
          .then(() => window.Clerk.signOut())
          .catch(() => {});
        await Promise.race([
          clerkSignOut,
          new Promise(resolve => window.setTimeout(resolve, 1200)),
        ]);
      }
      const destination = window.location.pathname.startsWith('/admin')
        ? '/admin/login'
        : `/?signed_out=${Date.now()}`;
      window.location.replace(destination);
    } catch (_error) {
      showToast('Authentication service unavailable. Please try again.', 'error');
    } finally {
      if (!signedOut) {
        signingOut = false;
        buttons.forEach(button => { button.disabled = false; });
        if (workspaceInitialized) void loadJobsFeed({ refreshSummary: true });
      }
    }
  }

  function bindAuthEvents() {
    const resetLink = window.location.hash.match(/^#reset-password=([A-Za-z0-9_.-]+)$/);
    const queryResetToken = startupParams.get('token');
    if (queryResetToken || resetLink) {
      pendingPasswordResetToken = queryResetToken || resetLink[1];
      const cleanedUrl = new URL(window.location.href);
      cleanedUrl.searchParams.delete('token');
      cleanedUrl.hash = '';
      window.history.replaceState(null, '', `${cleanedUrl.pathname}${cleanedUrl.search}`);
    }
    const googleButton = $('googleSignInBtn');
    const googleSignup = $('googleSignupWrap');
    if (googleButton && googleSignup) {
      authClient.request('/auth/google/status', { cache: 'no-store' })
        .then(response => response.ok ? response.json() : { enabled: false })
        .then(status => {
          googleSignup.hidden = !status.enabled;
          googleButton.hidden = !status.enabled;
        })
        .catch(() => {
          googleSignup.hidden = true;
          googleButton.hidden = true;
        });
    }
    const googleAuthResult = startupParams.get('google_auth');
    if (googleAuthResult === 'failed' && $('authStatusMsg')) {
      $('authStatusMsg').textContent = 'Google sign-in could not be completed. Please try again.';
    } else if (googleAuthResult === 'cancelled' && $('authStatusMsg')) {
      $('authStatusMsg').textContent = 'Google sign-in was cancelled.';
    }

    const passwordInput = $('authPassword');
    const passwordToggle = $('authPasswordToggle');
    if (passwordInput && passwordToggle) {
      passwordToggle.addEventListener('click', () => {
        const reveal = passwordInput.type === 'password';
        passwordInput.type = reveal ? 'text' : 'password';
        passwordToggle.textContent = reveal ? 'Hide' : 'Show';
        passwordToggle.setAttribute('aria-pressed', String(reveal));
      });
    }

    const form = $('authLoginForm');
    const authModeToggle = $('authModeToggle');
    if (authModeToggle) authModeToggle.addEventListener('click', () => setAuthMode(authMode === 'login' ? 'signup' : 'login'));
    $('forgotPasswordBtn')?.addEventListener('click', () => {
      $('resetEmail').value = $('authEmail')?.value.trim() || '';
      $('passwordResetRequestStatus').textContent = '';
      setAuthPanel('authPasswordResetRequestPanel');
    });
    ['backToSignInFromReset', 'backToSignInFromConfirm'].forEach(id => {
      $(id)?.addEventListener('click', () => showLoginPanel());
    });
    $('backToSignInFromTwoFactor')?.addEventListener('click', () => {
      showLoginPanel();
    });
    $('authTwoFactorForm')?.addEventListener('submit', event => {
      event.preventDefault();
      void completeTwoFactorSignIn();
    });
    bindAccountTwoFactor();

    $('authPasswordResetRequestForm')?.addEventListener('submit', async event => {
      event.preventDefault();
      const email = $('resetEmail').value.trim();
      const button = $('requestPasswordResetBtn');
      const status = $('passwordResetRequestStatus');
      if (!email) { status.textContent = 'Enter your account email.'; return; }
      button.disabled = true;
      status.textContent = 'Requesting a reset link…';
      try {
        const response = await authClient.requestPasswordReset(email);
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(payload.detail || 'Password recovery is temporarily unavailable.');
        status.textContent = payload.message || 'If the account exists, a reset link will be sent shortly.';
      } catch (error) {
        status.textContent = error?.message || 'Password recovery is temporarily unavailable.';
      } finally {
        button.disabled = false;
      }
    });

    $('authPasswordResetConfirmForm')?.addEventListener('submit', async event => {
      event.preventDefault();
      const password = $('resetNewPassword').value;
      const confirmation = $('resetConfirmPassword').value;
      const button = $('confirmPasswordResetBtn');
      const status = $('passwordResetConfirmStatus');
      if (password.length < 12) { status.textContent = 'Use at least 12 characters.'; return; }
      if (password !== confirmation) { status.textContent = 'The passwords do not match.'; return; }
      button.disabled = true;
      status.textContent = 'Updating your password…';
      try {
        const response = await authClient.confirmPasswordReset(pendingPasswordResetToken, password);
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(payload.detail || 'This reset link is invalid or expired. Request a new one.');
        pendingPasswordResetToken = '';
        $('resetNewPassword').value = '';
        $('resetConfirmPassword').value = '';
        setAuthMode('login');
        showLoginPanel(payload.message || 'Password updated. Sign in with your new password.');
      } catch (error) {
        status.textContent = error?.message || 'Unable to update the password. Request a new reset link.';
      } finally {
        button.disabled = false;
      }
    });
    if (form) {
      form.addEventListener('submit', async event => {
        event.preventDefault();
        const email = $('authEmail')?.value.trim() || '';
        const passwordInput = $('authPassword');
        const password = passwordInput?.value || '';
        const button = $('authLoginBtn');
        if (button) button.disabled = true;
        if ($('authStatusMsg')) $('authStatusMsg').textContent = authMode === 'signup' ? 'Creating your account…' : 'Signing in…';

        try {
          const response = authMode === 'signup'
            ? await authClient.request('/auth/signup', { method: 'POST', body: { name: $('authName')?.value.trim() || '', email, password } })
            : await authClient.login(email, password);
          if (!response.ok) {
            let detail = authMode === 'signup' ? 'Account creation failed. Check your details and try again.' : 'Sign-in failed. Check your credentials and try again.';
            try {
              const payload = await response.json();
              if (payload.detail) detail = payload.detail;
            } catch (_error) { /* Keep the generic message. */ }
            if (authMode === 'signup' && response.status === 409) {
              setAuthMode('login');
              $('authEmail').value = email;
              if (passwordInput) passwordInput.value = '';
            }
            if ($('authStatusMsg')) $('authStatusMsg').textContent = detail;
            return;
          }
          const authResult = await response.json().catch(() => ({}));
          if (authResult?.two_factor_required) {
            if (passwordInput) passwordInput.value = '';
            showTwoFactorPanel(authResult.methods || authResult.twoFactorMethods || []);
            return;
          }
          const user = authResult?.user;
          if (!user || !Number.isInteger(user.id) || !['admin', 'user'].includes(user.role)) {
            throw new Error('The authentication response was invalid. Please try again.');
          }
          if (passwordInput) passwordInput.value = '';
          if (user.role === 'admin') {
            document.body.classList.add('auth-ready');
            if ($('accountEmail')) $('accountEmail').textContent = user.email;
            if ($('accountRole')) $('accountRole').textContent = user.role;
          } else {
            showUserPanel(user);
          }
          // The successful response already contains the authenticated user.
          // Start the workspace immediately instead of serially repeating /auth/me.
          void initializeWorkspace(user, false, authResult.onboarding || null).catch(() => {
            if (!workspaceInitialized) showUnavailablePanel('Signed in, but the workspace could not be initialized. Refresh and try again.');
          });
        } catch (_error) {
          if ($('authStatusMsg')) $('authStatusMsg').textContent = 'Authentication service unavailable. Please try again.';
        } finally {
          if (button) button.disabled = false;
        }
      });
    }

    ['headerLogoutBtn', 'accountLogoutBtn', 'authUserLogoutBtn'].forEach(id => {
      const button = $(id);
      if (button) button.addEventListener('click', signOut);
    });

    const retryButton = $('authRetryBtn');
    if (retryButton) retryButton.addEventListener('click', async () => {
      await initializeClerk();
      await refreshAuthentication();
    });
  }

  async function init() {
    initSidebarToggle();
    initThemeSystem();
    bindAuthEvents();
    setAuthPanel('authLoadingPanel');
    await initializeClerk();
    await refreshAuthentication();
    authInitializationComplete = true;
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

})();

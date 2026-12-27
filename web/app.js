const COMMAND_DETAILS = {
  support: {
    lock: 'Offline · No app inventory',
    badgeClass: 'badge badge-success',
    explanation: 'Prints links. You choose whether to open them. Nothing is sent to Gumroad.',
  },
  check: {
    lock: 'Read-only · No mutation lock',
    badgeClass: 'badge badge-success',
    explanation: 'Inspects Homebrew, MAS, direct releases, and IDE skills without changing installed bundles.',
  },
  update: {
    lock: 'Takes update.lock · Safe mutations',
    badgeClass: 'badge badge-warn',
    explanation: 'Runs recovery preflight, refreshes metadata, upgrades managed apps, and updates supported skills.',
  },
  list: {
    lock: 'Read-only · Local inventory',
    badgeClass: 'badge badge-success',
    explanation: 'Lists every installed .app bundle, its CFBundleIdentifier, and its assigned updater channel.',
  },
  'adopt stats': {
    lock: 'Takes update.lock · Conservative',
    badgeClass: 'badge badge-info',
    explanation: 'Registers Stats with Homebrew only when installed and cask versions match exactly.',
  },
  'skills check': {
    lock: 'Read-only · Independent of MAS',
    badgeClass: 'badge badge-success',
    explanation: 'Audits all 14 IDE skill roots without invoking Homebrew or App Store discovery.',
  },
  'skills update': {
    lock: 'Takes update.lock · Journaled',
    badgeClass: 'badge badge-warn',
    explanation: 'Safely fast-forwards gstack and replaces verified catalog skills while protecting custom edits.',
  },
};

const copyTimers = new WeakMap();
let lastAnnouncement = '';

function getRenderedScheme() {
  const meta = document.querySelector('meta[name="color-scheme"]');
  const content = meta?.getAttribute('content') || 'light dark';
  if (content === 'light' || content === 'dark') return content;
  return matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

function setupThemeToggle() {
  const button = document.getElementById('theme-toggle');
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (!button || !meta) return;

  button.addEventListener('click', () => {
    const target = getRenderedScheme() === 'dark' ? 'light' : 'dark';
    const osDark = matchMedia('(prefers-color-scheme: dark)').matches;
    const matchesSystem = target === (osDark ? 'dark' : 'light');

    try {
      if (matchesSystem) localStorage.removeItem('color-scheme');
      else localStorage.setItem('color-scheme', target);
    } catch {}
    meta.setAttribute('content', matchesSystem ? 'light dark' : target);
  });

  window.addEventListener('storage', (event) => {
    if (event.key === 'color-scheme') {
      meta.setAttribute('content', event.newValue ?? 'light dark');
    }
  });
}

function legacyCopy(text) {
  const field = Object.assign(document.createElement('textarea'), { value: text });
  field.setAttribute('readonly', '');
  field.style.cssText = 'position:fixed;inset-block-start:0;opacity:0';
  document.body.append(field);
  field.select();
  try {
    return document.execCommand('copy');
  } finally {
    field.remove();
  }
}

function reportCopyResult(button, ok) {
  const tip = button.nextElementSibling;
  clearTimeout(copyTimers.get(button));
  button.removeAttribute('data-copied');
  button.removeAttribute('data-failed');

  let message = ok ? 'Copied' : 'Copy failed';
  if (message === lastAnnouncement) message += '\u00A0';
  lastAnnouncement = message;

  if (tip) tip.textContent = '';
  void button.offsetWidth;
  button.setAttribute(ok ? 'data-copied' : 'data-failed', '');
  requestAnimationFrame(() => {
    if (tip) tip.textContent = message;
  });

  copyTimers.set(button, setTimeout(() => {
    button.removeAttribute('data-copied');
    button.removeAttribute('data-failed');
    if (tip) tip.textContent = '';
  }, 2000));
}

async function copyFromTarget(button, target) {
  const text = target.matches('input, textarea') ? target.value : target.innerText.trim();
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    reportCopyResult(button, true);
  } catch {
    reportCopyResult(button, legacyCopy(text));
  }
}

function selectTab(tabsContainer, nextTab) {
  const tabs = [...tabsContainer.querySelectorAll('[role="tab"]')];
  const panels = [...tabsContainer.querySelectorAll('[role="tabpanel"]')];

  const applySelection = () => {
    for (const tab of tabs) {
      const active = tab === nextTab;
      tab.setAttribute('aria-selected', String(active));
      tab.toggleAttribute('focusgroupstart', active);
    }
    for (const panel of panels) {
      const active = panel.getAttribute('aria-labelledby') === nextTab.id;
      if (active) {
        panel.removeAttribute('hidden');
        panel.setAttribute('tabindex', '0');
      } else {
        panel.setAttribute('hidden', 'until-found');
        panel.removeAttribute('tabindex');
      }
    }
  };

  if (document.startViewTransition) {
    document.startViewTransition(applySelection);
  } else {
    applySelection();
  }
  nextTab.scrollIntoView({ block: 'nearest', inline: 'nearest', container: 'nearest' });
}

function setupTabs() {
  const container = document.getElementById('simulator-tabs');
  if (!container) return;
  const tabs = [...container.querySelectorAll('[role="tab"]')];

  for (const tab of tabs) {
    tab.addEventListener('click', () => selectTab(container, tab));
    tab.addEventListener('focus', () => selectTab(container, tab));
  }

  container.addEventListener('keydown', (event) => {
    if (Object.hasOwn(HTMLElement.prototype, 'focusGroup')) return;
    const index = tabs.indexOf(document.activeElement);
    if (index === -1) return;
    const delta = event.key === 'ArrowRight' ? 1 : event.key === 'ArrowLeft' ? -1 : 0;
    if (!delta) return;
    event.preventDefault();
    tabs[(index + delta + tabs.length) % tabs.length].focus();
  });

  container.addEventListener('beforematch', (event) => {
    const panel = event.target.closest('[role="tabpanel"]');
    const owner = panel && document.getElementById(panel.getAttribute('aria-labelledby'));
    if (owner) selectTab(container, owner);
  });
}

function reorderNodes(container, orderedNodes) {
  const move = Object.hasOwn(Element.prototype, 'moveBefore')
    ? (node) => container.moveBefore(node, null)
    : (node) => container.append(node);
  for (const node of orderedNodes) move(node);
}

function sortTableByButton(table, sourceButton) {
  const th = sourceButton.closest('th');
  if (!th) return;
  const direction = th.getAttribute('aria-sort') === 'ascending' ? 'descending' : 'ascending';
  const factor = direction === 'ascending' ? 1 : -1;
  const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
  const tbody = table.tBodies[0];
  const columnIndex = th.cellIndex;

  for (const header of table.tHead.rows[0].cells) header.removeAttribute('aria-sort');
  th.setAttribute('aria-sort', direction);

  const rows = [...tbody.rows].sort((a, b) => {
    const aCell = a.cells[columnIndex];
    const bCell = b.cells[columnIndex];
    const aVal = aCell.dataset.value ?? aCell.textContent.trim();
    const bVal = bCell.dataset.value ?? bCell.textContent.trim();
    return factor * (th.dataset.type === 'number' ? aVal - bVal : collator.compare(aVal, bVal));
  });

  const applySort = () => reorderNodes(tbody, rows);
  if (table.startViewTransition) table.startViewTransition(applySort);
  else if (document.startViewTransition) document.startViewTransition(applySort);
  else applySort();

  const status = document.getElementById('table-sort-status');
  if (status) {
    status.textContent = `Sorted by ${sourceButton.textContent.trim()}, ${direction}, ${rows.length} rows`;
  }
}

function toggleAccordion(accordion, sourceButton) {
  const expand = sourceButton.getAttribute('aria-expanded') !== 'true';
  for (const details of accordion.querySelectorAll(':scope > details')) {
    details.open = expand;
  }
  sourceButton.setAttribute('aria-expanded', String(expand));
}

function setupCommandsAndFallbacks() {
  document.addEventListener('command', (event) => {
    if (event.command.startsWith('--copy')) {
      copyFromTarget(event.source, event.target);
    } else if (event.command === '--sort') {
      sortTableByButton(event.target, event.source);
    } else if (event.command === '--toggle-all') {
      toggleAccordion(event.target, event.source);
    }
  }, true);

  if (!('CommandEvent' in window)) {
    document.addEventListener('click', (event) => {
      const button = event.target.closest('button[command][commandfor]');
      if (!button) return;
      const target = document.getElementById(button.getAttribute('commandfor'));
      const command = button.getAttribute('command');
      if (!target) return;
      if (command.startsWith('--copy')) copyFromTarget(button, target);
      else if (command === '--sort') sortTableByButton(target, button);
      else if (command === '--toggle-all') toggleAccordion(target, button);
      else if (command === 'show-modal' && target.showModal) target.showModal();
      else if (command === 'close' && target.close) target.close();
    });
  }

  document.addEventListener('toggle', (event) => {
    if (!event.target.matches('#safeguards-accordion > details')) return;
    const accordion = event.target.parentElement;
    const button = accordion.querySelector(':scope > .accordion-header [command="--toggle-all"]');
    if (!button) return;
    const items = accordion.querySelectorAll(':scope > details');
    button.setAttribute('aria-expanded', String(Array.prototype.every.call(items, (d) => d.open)));
  }, { capture: true });
}

function setupDialogFallbacks() {
  const dialog = document.getElementById('architecture-dialog');
  if (!dialog) return;

  dialog.addEventListener('close', () => {
    dialog.returnValue = '';
  });

  if (!('closedBy' in HTMLDialogElement.prototype)) {
    let pressedOutside = false;
    const isOutside = (event) => {
      const rect = dialog.getBoundingClientRect();
      return event.clientX < rect.left || event.clientX > rect.right ||
        event.clientY < rect.top || event.clientY > rect.bottom;
    };
    dialog.addEventListener('pointerdown', (event) => {
      pressedOutside = isOutside(event);
    });
    dialog.addEventListener('pointerup', (event) => {
      if (pressedOutside && isOutside(event)) dialog.close();
    });
  }
}

function setupCommandBuilder() {
  const commandEl = document.getElementById('builder-command-text');
  const badgeEl = document.getElementById('builder-lock-badge');
  const explanationEl = document.getElementById('builder-explanation');
  const radios = [...document.querySelectorAll('input[name="subcommand"]')];
  const flags = [
    document.getElementById('flag-json'),
    document.getElementById('flag-plain'),
    document.getElementById('flag-dry-run'),
  ].filter(Boolean);
  if (!commandEl || !badgeEl || !explanationEl) return;

  const refresh = () => {
    const selected = radios.find((radio) => radio.checked)?.value || 'check';
    const supportsDryRun = selected === 'update' || selected === 'adopt stats';
    const dryRunBox = document.getElementById('flag-dry-run');
    if (dryRunBox) dryRunBox.disabled = !supportsDryRun;

    const activeFlags = flags
      .filter((flag) => flag.checked && !flag.disabled)
      .map((flag) => flag.value);
    commandEl.textContent = ['update-apps', ...activeFlags, selected].join(' ');

    const isDryRun = supportsDryRun && dryRunBox?.checked;
    const details = isDryRun ? COMMAND_DETAILS.check : COMMAND_DETAILS[selected];
    badgeEl.className = isDryRun ? 'badge badge-success' : details.badgeClass;
    badgeEl.textContent = isDryRun ? 'Dry-run · No mutation lock' : details.lock;
    explanationEl.textContent = isDryRun
      ? 'Previews the exact operation without modifying bundles or package registrations.'
      : details.explanation;
  };

  for (const control of [...radios, ...flags]) {
    control.addEventListener('change', refresh);
  }
  refresh();
}

function setupProviderFilter() {
  const input = document.getElementById('provider-search');
  const table = document.getElementById('provider-table');
  const countEl = document.getElementById('filter-count');
  if (!input || !table || !countEl) return;

  const rows = [...table.tBodies[0].rows];
  input.addEventListener('input', () => {
    const query = input.value.trim().toLowerCase();
    let visible = 0;
    for (const row of rows) {
      const match = !query || row.textContent.toLowerCase().includes(query);
      row.hidden = !match;
      if (match) visible += 1;
    }
    countEl.textContent = `Showing ${visible} of ${rows.length} providers`;
  });
}

setupThemeToggle();
setupTabs();
setupCommandsAndFallbacks();
setupDialogFallbacks();
setupCommandBuilder();
setupProviderFilter();

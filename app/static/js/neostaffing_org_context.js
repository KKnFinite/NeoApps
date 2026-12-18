/* Keep Operational Structure navigation local to this tab, account and gateway. */
(() => {
    'use strict';

    const structure = document.querySelector('[data-org-structure]');
    if (!structure) return;
    const key = `neostaffing.org.structure:${structure.dataset.orgStructure}`;
    // Only a reload or an edit/selection within this structure continues the visit.
    let continuing = false;
    structure.addEventListener('submit', () => { continuing = true; }, true);
    structure.addEventListener('click', event => {
        if (!event.ctrlKey && !event.metaKey && !event.shiftKey && event.target.closest('[data-org-tree] a')) {
            continuing = true;
        }
    });
    let saved;
    try {
        saved = JSON.parse(sessionStorage.getItem(key) || '{}');
        sessionStorage.removeItem(key);
        const reload = performance.getEntriesByType('navigation')[0]?.type === 'reload';
        if (!saved.from || (reload ? saved.from !== location.href.split('#')[0]
                                   : !saved.continuing || document.referrer !== saved.from)) saved = {};
    } catch {
        saved = {};
    }

    const tree = structure.querySelector('[data-org-tree]');
    const inspector = structure.querySelector('[data-org-inspector]');
    const selected = structure.dataset.orgSelected;
    const branches = [...tree.querySelectorAll('[data-org-branch]')];
    const sections = [...inspector.querySelectorAll('[data-org-section]')];
    const branchState = saved.branches || {};
    const inspectorState = saved.inspectors || {};
    window.addEventListener('pageshow', event => {
        if (!event.persisted) return;
        continuing = false;
        for (const item of [...branches, ...sections]) item.open = false;
    });

    for (const branch of branches) {
        const open = branchState[branch.dataset.orgBranch];
        if (typeof open === 'boolean') branch.open = open;
    }
    const previousSections = inspectorState[selected] || inspectorState[saved.selected] || {};
    for (const section of sections) {
        const open = previousSections[section.dataset.orgSection];
        if (typeof open === 'boolean') section.open = open;
    }

    if (saved.scroll) {
        requestAnimationFrame(() => {
            tree.scrollTop = saved.scroll.tree;
            inspector.scrollTop = saved.scroll.inspector;
            const top = saved.scroll.inspectorOffset == null
                ? saved.scroll.page
                : scrollY + inspector.getBoundingClientRect().top - saved.scroll.inspectorOffset;
            window.scrollTo(0, top);
        });
    }

    window.addEventListener('pagehide', () => {
        for (const branch of branches) branchState[branch.dataset.orgBranch] = branch.open;
        inspectorState[selected] = Object.fromEntries(
            sections.map(section => [section.dataset.orgSection, section.open]));
        const rect = inspector.getBoundingClientRect();
        const scroll = {
            page: scrollY,
            tree: tree.scrollTop,
            inspector: inspector.scrollTop,
            inspectorOffset: rect.bottom > 0 && rect.top < innerHeight ? rect.top : null,
        };
        try {
            sessionStorage.setItem(key, JSON.stringify({
                from: location.href.split('#')[0], branches: branchState, inspectors: inspectorState, selected, continuing, scroll,
            }));
        } catch {
            // Private browsing or storage limits may prevent saving tab state.
        }
    });
})();

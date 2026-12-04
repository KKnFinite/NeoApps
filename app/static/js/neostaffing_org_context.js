/* Keep Operational Structure navigation local to this tab, account and gateway. */
(() => {
    'use strict';

    const structure = document.querySelector('[data-org-structure]');
    if (!structure) return;
    const key = `neostaffing.org.structure:${structure.dataset.orgStructure}`;
    let saved;
    try {
        saved = JSON.parse(sessionStorage.getItem(key) || '{}');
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
    const selectedLink = tree.querySelector('[aria-current="page"]');
    const ancestors = branches.filter(branch =>
        branch.dataset.orgBranch !== selected && branch.contains(selectedLink));
    const ancestorIds = ancestors.map(branch => branch.dataset.orgBranch);

    for (const branch of branches) {
        const open = branchState[branch.dataset.orgBranch];
        if (typeof open === 'boolean') branch.open = open;
    }
    if (selected && saved.selected === selected && saved.ancestors?.join() !== ancestorIds.join()) {
        // A moved unit may now sit under a collapsed branch. Reveal only its new path.
        for (const branch of ancestors) branch.open = true;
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
                branches: branchState, inspectors: inspectorState, selected, ancestors: ancestorIds, scroll,
            }));
        } catch {
            // Private browsing or storage limits may prevent saving tab state.
        }
    });
})();

// Local decoration only. The server owns node access, links and selected sort.
(() => {
    const root = document.querySelector('[data-reactor]');
    if (!root) return;
    const traces = root.querySelector('.reactor-traces');
    const core = root.querySelector('.reactor-core');
    const toggle = document.querySelector('[data-gateway-shell-header] .reactor-toggle');
    const motion = matchMedia('(prefers-reduced-motion: reduce)');
    const mobile = matchMedia('(max-width: 900px) and (orientation: portrait)');
    const cards = [...root.querySelectorAll('.gateway-node-card')];
    const pulses = new Map();
    let paused = motion.matches;
    let visible = true;

    function sync() {
        root.classList.toggle('moving', visible && !paused && !document.hidden);
        toggle.toggleAttribute('data-stopped', paused);
        toggle.setAttribute('aria-label', paused ? 'Play animation' : 'Pause animation');
    }

    function draw() {
        const box = root.getBoundingClientRect();
        const hub = core.getBoundingClientRect();
        const cx = hub.left - box.left + hub.width / 2;
        const cy = hub.top - box.top + hub.height / 2;
        const radius = hub.width * .335;
        const fragment = document.createDocumentFragment();
        pulses.clear();
        cards.forEach((card, index) => {
            const rect = card.getBoundingClientRect();
            if (!rect.width) return;
            const left = rect.left < hub.left + hub.width / 2;
            const dir = left ? 1 : -1;
            const x = (left !== mobile.matches ? rect.right : rect.left) - box.left;
            const y = rect.top - box.top + rect.height / 2;
            const css = getComputedStyle(card);
            const accent = css.getPropertyValue('--accent').trim();
            const row = Number(css.gridRowStart) - 1;
            const angle = mobile.matches ? .72 - .27 * row : (row - 1.5) * .5;
            const endX = cx - dir * radius * Math.cos(angle);
            const endY = cy + radius * Math.sin(angle);
            let route;
            if (mobile.matches) {
                const offset = box.width * (.055 - .014 * row);
                const lane = left ? offset : box.width - offset;
                const bend = box.width * .05;
                route = 'M '+x+' '+y+' L '+lane+' '+(y-Math.abs(x-lane))+' V '+(endY+bend)+' L '+(lane+dir*bend)+' '+endY+' H '+endX;
            } else {
                const elbow = x + (endX - x) * .32;
                route = 'M '+x+' '+y+' H '+elbow+' L '+endX+' '+endY;
            }
            // The beam and the moving highlight share exactly one route.
            const line = document.createElementNS(traces.namespaceURI, 'path');
            line.setAttribute('d', route);
            line.setAttribute('pathLength', '100');
            line.setAttribute('stroke', accent);
            line.setAttribute('stroke-width', mobile.matches ? '1.25' : '2');
            line.setAttribute('opacity', card.href ? '.95' : '.23');
            fragment.append(line);
            if (!card.href) return;
            const pulse = line.cloneNode();
            pulse.setAttribute('class', 'pulse');
            pulse.setAttribute('stroke', '#fff');
            pulse.style.filter = 'drop-shadow(0 0 3px '+accent+') drop-shadow(0 0 5px '+accent+')';
            pulse.style.animationDelay = (-index * .36) + 's';
            pulses.set(card, pulse);
            fragment.append(pulse);
        });
        traces.replaceChildren(fragment);
    }

    cards.forEach(card => {
        function highlight() {
            pulses.get(card)?.classList.toggle('hot', card.matches(':hover,:focus-visible,:active'));
        }
        for (const event of ['pointerenter','pointerleave','focus','blur','pointerdown','pointerup']) {
            card.addEventListener(event, highlight);
        }
    });
    toggle.hidden = false;
    toggle.addEventListener('click', () => { paused = !paused; sync(); });
    motion.addEventListener('change', () => { paused = motion.matches; sync(); });
    document.addEventListener('visibilitychange', sync);
    window.addEventListener('pagehide', () => root.classList.remove('moving'));
    window.addEventListener('pageshow', sync);
    new IntersectionObserver(([entry]) => { visible = entry.isIntersecting; sync(); }).observe(root);
    new ResizeObserver(draw).observe(root);
    mobile.addEventListener('change', draw);
    sync();
})();

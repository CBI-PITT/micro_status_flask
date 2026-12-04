document.querySelectorAll('[data-dataset-copy]').forEach(tab => {
    tab.addEventListener('click', () => {
        const selected = tab.dataset.datasetCopy;
        document.querySelectorAll('[data-dataset-copy]').forEach(other => {
            const active = other.dataset.datasetCopy === selected;
            other.classList.toggle('active', active);
            other.setAttribute('aria-selected', String(active));
        });
        document.querySelectorAll('[data-copy-panel]').forEach(panel => {
            panel.hidden = panel.dataset.copyPanel !== selected;
        });
        const url = new URL(window.location.href);
        url.searchParams.set('copy', selected);
        window.history.replaceState(null, '', url);
    });
});

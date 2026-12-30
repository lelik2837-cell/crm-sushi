(() => {
    const form = document.getElementById('po-filters');
    document.addEventListener('change', event => {
        if (event.target.matches('.po-switch input[form="po-filters"]')) form.requestSubmit();
    });
    const day = form.elements.date;
    const picker = day && window.flatpickr && flatpickr(day, {
        altInput: true, altFormat: 'd.m.Y', dateFormat: 'Y-m-d', disableMobile: true
    });
    if (picker) picker.altInput.setAttribute('aria-label', 'Дата');
    form.querySelectorAll('[data-step]').forEach(button => {
        button.addEventListener('click', () => {
            const step = Number(button.dataset.step);
            if (picker) {
                const next = new Date(picker.selectedDates[0]);
                next.setDate(next.getDate() + step);
                picker.setDate(next);
            } else {
                day.stepUp(step);
            }
            form.requestSubmit();
        });
    });
    const key = location.pathname + '-scroll';
    form.addEventListener('submit', () => sessionStorage.setItem(key, window.scrollY));
    const scroll = sessionStorage.getItem(key);
    if (scroll !== null) {
        sessionStorage.removeItem(key);
        window.scrollTo(0, Number(scroll));
    }
})();

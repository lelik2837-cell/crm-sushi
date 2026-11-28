(() => {
    const page = document.querySelector('.vacancy-page');
    if (!page) return;
    const storageKey = 'vacancies:return:' + page.dataset.tab + ':' +
        (page.dataset.tab === 'settings' ? page.dataset.section : 'applications');
    let savedPhoneHistory = [];
    // Restore only after a form submission, not after switching sections.
    try {
        const saved = JSON.parse(sessionStorage.getItem(storageKey) || 'null');
        sessionStorage.removeItem(storageKey);
        if (saved) {
            savedPhoneHistory = saved.phoneHistory || [];
            (saved.open || []).forEach(id => {
                document.getElementById(id)?.classList.add('show');
                page.querySelector(`[aria-controls="${id}"]`)?.setAttribute('aria-expanded', 'true');
            });
            requestAnimationFrame(() => window.scrollTo(0, saved.scroll || 0));
        }
    } catch (_) { /* Navigation remains available without storage. */ }
    page.addEventListener('submit', event => {
        const form = event.target;
        if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) {
            event.preventDefault();
            return;
        }
        if (form.method.toLowerCase() !== 'post') return;
        try {
            sessionStorage.setItem(storageKey, JSON.stringify({
                scroll: window.scrollY,
                open: [...page.querySelectorAll('tr.collapse.show')].map(el => el.id),
                phoneHistory: [...page.querySelectorAll('[data-phone-history][aria-expanded="true"]')].map(el => el.dataset.phoneHistory),
            }));
        } catch (_) { /* Storage may be unavailable in private browsing. */ }
    });
    const loadPhoneData = async (url, method = 'GET') => {
        const response = await fetch(url, {method, credentials: 'same-origin', cache: 'no-store', headers: {'Accept': 'application/json'}});
        if (!response.ok || response.redirected || !response.headers.get('content-type')?.includes('application/json')) {
            throw new Error('Не удалось загрузить данные. Проверьте доступ и попробуйте ещё раз.');
        }
        return response.json();
    };
    const renderPhoneHistory = (id, views) => {
        const list = document.getElementById('phone-views-' + id).querySelector('[data-phone-view-list]');
        list.replaceChildren();
        if (!views.length) {
            list.textContent = 'Телефон пока никто не смотрел.';
            return;
        }
        views.forEach(view => {
            const row = document.createElement('div');
            row.className = 'vacancy-phone-view';
            const name = document.createElement('strong');
            name.textContent = view.user_name;
            const details = document.createElement('span');
            details.className = 'text-muted';
            details.textContent = view.role + ' · ' + view.viewed_at;
            row.append(name, details);
            list.append(row);
        });
    };
    page.querySelectorAll('[data-reveal-phone]').forEach(button => {
        button.addEventListener('click', async () => {
            if (button.disabled) return;
            const id = button.dataset.revealPhone;
            const cell = button.closest('[data-phone-cell]');
            const error = cell.querySelector('[data-phone-error]');
            button.disabled = true;
            button.textContent = 'Загрузка…';
            error.textContent = '';
            try {
                const data = await loadPhoneData(button.dataset.url, 'POST');
                const number = cell.querySelector('[data-phone-number]');
                number.textContent = data.phone;
                number.hidden = false;
                button.hidden = true;
                const badge = page.querySelector(`[data-application-status="${id}"]`);
                badge.textContent = data.status_label;
                badge.className = 'badge bg-' + data.status_color;
                const select = page.querySelector(`[data-application-status-select="${id}"]`);
                if (select) select.value = data.status;
                renderPhoneHistory(id, data.views);
            } catch (err) {
                error.textContent = err.message;
            } finally {
                button.disabled = false;
                button.textContent = 'Посмотреть телефон';
            }
        });
    });
    page.querySelectorAll('[data-phone-history]').forEach(button => {
        button.addEventListener('click', async () => {
            const id = button.dataset.phoneHistory;
            const panel = document.getElementById('phone-views-' + id);
            if (!panel.hidden) {
                panel.hidden = true;
                button.setAttribute('aria-expanded', 'false');
                return;
            }
            panel.hidden = false;
            button.setAttribute('aria-expanded', 'true');
            button.disabled = true;
            const list = panel.querySelector('[data-phone-view-list]');
            list.textContent = 'Загрузка…';
            try {
                const data = await loadPhoneData(button.dataset.url);
                renderPhoneHistory(id, data.views);
            } catch (err) {
                list.textContent = err.message;
            } finally {
                button.disabled = false;
            }
        });
    });
    savedPhoneHistory.forEach(id => page.querySelector(`[data-phone-history="${id}"]`)?.click());
    page.querySelectorAll('[data-field-type]').forEach(select => {
        const form = select.closest('form');
        const descriptions = {
            text: 'Одна строка — например, возраст или район проживания.',
            textarea: 'Несколько строк — удобно для рассказа об опыте работы.',
            select: 'Кандидат выберет один из вариантов, которые вы укажете ниже.',
            branches: 'Кандидат сможет отметить несколько действующих филиалов.',
        };
        const update = () => {
            const isSelect = select.value === 'select';
            form.querySelector('[data-field-options]').hidden = !isSelect;
            form.querySelector('[name="options"]').required = isSelect;
            const branchesBlock = form.querySelector('[data-field-branches]');
            if (branchesBlock) branchesBlock.hidden = select.value !== 'branches';
            form.querySelector('[data-type-hint]').textContent = descriptions[select.value];
        };
        select.addEventListener('change', update);
        update();
    });
    page.querySelectorAll('.modal').forEach(modal => {
        modal.addEventListener('shown.bs.modal', () => modal.querySelector('input:not([type="hidden"])')?.focus());
    });
    page.querySelectorAll('[data-access-view]').forEach(view => {
        const edit = document.getElementById('edit_' + view.dataset.accessView);
        view.addEventListener('change', () => {
            if (!view.checked) edit.checked = false;
        });
        edit.addEventListener('change', () => {
            if (edit.checked) view.checked = true;
        });
    });
    page.querySelectorAll('[data-copy]').forEach(button => {
        button.addEventListener('click', async () => {
            const input = document.getElementById(button.dataset.copy);
            const status = document.getElementById('vacancy-copy-status');
            try {
                await navigator.clipboard.writeText(input.value);
                status.textContent = 'Скопировано';
            } catch (_) {
                input.focus();
                input.select();
                status.textContent = 'Текст выделен. Нажмите Ctrl+C или ⌘C, чтобы скопировать.';
            }
        });
    });
    page.querySelectorAll('[data-card-image]').forEach(input => {
        let objectUrl;
        input.addEventListener('change', () => {
            input.setCustomValidity('');
            const file = input.files[0];
            if (!file) return;
            if (file.size > 5 * 1024 * 1024) {
                input.setCustomValidity('Выберите картинку до 5 МБ');
                input.reportValidity();
                return;
            }
            if (objectUrl) URL.revokeObjectURL(objectUrl);
            objectUrl = URL.createObjectURL(file);
            const image = new Image();
            image.alt = 'Предпросмотр картинки';
            image.src = objectUrl;
            input.closest('form').querySelector('[data-card-preview]').replaceChildren(image);
            const remove = input.closest('form').querySelector('[name="remove_image"]');
            if (remove) remove.checked = false;
        });
    });
})();

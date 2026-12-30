(() => {
    const list = document.getElementById('receipt-list');
    const refresh = document.getElementById('receipt-refresh');
    const error = document.getElementById('receipt-error');
    const dialog = document.getElementById('receipt-dialog');
    const events = document.getElementById('receipt-events');
    const form = document.getElementById('po-filters');
    const number = form.elements.number;
    const phone = form.elements.phone;
    const url = new URL(location.href);
    url.searchParams.delete('phone');
    url.searchParams.set('date', list.dataset.day);
    let saving = 0;
    let loading;
    let errorTimer;
    let searchTimer;
    let refreshPending = false;

    function maskPhone() {
        const digits = value => value.replace(/\D/g, '').replace(/^[78]/, '').slice(0, 10);
        const format = value => [value.slice(0, 3), value.slice(3, 6), value.slice(6, 8), value.slice(8)]
            .filter(Boolean).join('-');
        const before = phone.value.slice(0, phone.selectionStart);
        const masked = format(digits(phone.value));
        if (phone.value !== masked) {
            phone.value = masked;
            const position = format(digits(before)).length;
            phone.setSelectionRange(position, position);
        }
    }

    function search() {
        clearTimeout(searchTimer);
        loading?.abort();
        url.searchParams.delete('page');
        if (number.value.trim()) url.searchParams.set('number', number.value.trim());
        else url.searchParams.delete('number');
        history.replaceState(history.state, '', url);
        refreshPending = true;
        searchTimer = setTimeout(updateList, number.value || phone.value ? 150 : 0);
    }

    maskPhone();
    phone.addEventListener('input', () => {
        maskPhone();
        search();
    });
    number.addEventListener('input', search);

    // При смене даты, категории или страницы телефон остаётся только в теле запроса.
    form.addEventListener('formdata', event => {
        if (!phone.value) event.formData.delete('phone');
        if (!['unprinted', 'cancelled'].includes(event.formData.get('status'))) event.formData.delete('return_status');
    });
    form.addEventListener('submit', event => {
        clearTimeout(searchTimer);
        if (!phone.value) return;
        const params = new URLSearchParams(new FormData(form));
        params.delete('phone');
        if (event.submitter?.name === 'page') params.set('page', event.submitter.value);
        form.action = location.pathname + '?' + params;
        form.method = 'post';
    });

    function showError(message) {
        error.textContent = message;
        error.hidden = false;
        clearTimeout(errorTimer);
        errorTimer = setTimeout(() => { error.hidden = true; }, 6000);
    }

    async function updateList() {
        if (saving || document.hidden || dialog.open || (loading && !loading.signal.aborted)) return;
        clearTimeout(searchTimer);
        const request = new AbortController();
        loading = request;
        const target = new URL(url);
        target.searchParams.set('list', '1');
        refresh.disabled = true;
        try {
            const response = await fetch(target, {
                signal: request.signal, cache: 'no-store', redirect: 'error',
                ...(phone.value && {method: 'POST', body: new URLSearchParams({phone: phone.value})})
            });
            if (!response.ok) throw new Error();
            const html = await response.text();
            if (request.signal.aborted) return;
            refreshPending = false;
            const focused = list.contains(document.activeElement) && document.activeElement.id;
            list.innerHTML = html;
            if (focused) document.getElementById(focused)?.focus({preventScroll: true});
        } catch (err) {
            if (err.name !== 'AbortError') showError('Не удалось обновить список. Обновите страницу.');
        } finally {
            if (loading === request) {
                loading = null;
                refresh.disabled = false;
            }
        }
    }

    async function showHistory(button) {
        loading?.abort();
        document.getElementById('receipt-title').textContent = button.getAttribute('aria-label');
        events.textContent = 'Загружаем историю…';
        dialog.showModal();
        const request = new AbortController();
        dialog.addEventListener('close', () => request.abort(), {once: true});
        try {
            const response = await fetch(button.dataset.url, {
                signal: request.signal, cache: 'no-store', redirect: 'error'
            });
            if (!response.ok) throw new Error();
            events.innerHTML = await response.text();
            events.scrollTop = 0;
        } catch (err) {
            if (err.name !== 'AbortError') events.textContent = 'Не удалось загрузить историю. Обновите список и попробуйте снова.';
        }
    }

    dialog.addEventListener('click', event => {
        if (event.target !== dialog) return;
        const box = dialog.getBoundingClientRect();
        if (event.clientX < box.left || event.clientX > box.right ||
            event.clientY < box.top || event.clientY > box.bottom) dialog.close();
    });

    list.addEventListener('click', async event => {
        const toggle = event.target.closest('.receipt-check button[data-target]');
        if (toggle) {
            document.getElementById('status-' + toggle.dataset.target).checked = true;
            form.requestSubmit();
            return;
        }
        const history = event.target.closest('.receipt-history');
        if (history) return showHistory(history);
        const button = event.target.closest('.receipt-mark, .receipt-prepared input');
        if (!button || button.disabled) return;
        // Ответ старого запроса не должен затереть только что поставленную отметку.
        loading?.abort();
        saving++;
        const row = button.closest('article');
        const controls = row.querySelectorAll('button:enabled, input:enabled');
        controls.forEach(control => { control.disabled = true; });
        const preparing = button.matches('input');
        const removing = button.classList.contains('receipt-remove');
        const printed = button.getAttribute('aria-pressed') !== 'true';
        const field = preparing ? 'prepared' : removing ? 'removed' : 'printed';
        const payload = {[field]: preparing ? button.checked : printed};
        if (field === 'printed') payload.amount_cents = Number(button.dataset.cents);
        try {
            const response = await fetch(button.dataset.url, {
                method: 'POST', redirect: 'error', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify(payload)
            });
            const result = await response.json().catch(() => ({}));
            if (response.status === 409 || response.status === 404) {
                if (preparing) button.checked = !payload.prepared;
                showError(result.error || 'Заказ недоступен. Обновите список.');
                refreshPending = true;
                return;
            }
            if (!response.ok || result[field] !== payload[field]) throw new Error(result.error);
            // Пересчитываем остаток по всем страницам и пополняем текущую страницу.
            refreshPending = true;
            if (preparing) return;
            if (removing || (printed && document.getElementById('status-unprinted').checked)) {
                row.remove();
                return;
            }
            button.setAttribute('aria-pressed', String(printed));
            if (button.classList.contains('needs-reprint')) {
                button.classList.remove('needs-reprint');
                button.querySelector('.bi-printer').classList.replace('bi-printer', 'bi-square');
                button.querySelector('span').textContent = 'Распечатано';
                button.setAttribute('aria-label', button.getAttribute('aria-label').replace('Перепечатать', 'Распечатано'));
                button.parentElement.querySelector('.receipt-warning').remove();
            }
        } catch (err) {
            if (preparing) button.checked = !payload.prepared;
            showError('Не удалось сохранить отметку. Обновите список и попробуйте ещё раз.');
        } finally {
            controls.forEach(control => { control.disabled = false; });
            saving--;
            if (refreshPending) updateList();
        }
    });

    refresh.addEventListener('click', updateList);
    dialog.addEventListener('close', () => { if (refreshPending) updateList(); });
    document.addEventListener('visibilitychange', () => { if (refreshPending) updateList(); });
    setInterval(updateList, 60000);
})();

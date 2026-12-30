(() => {
    const list = document.getElementById('receipt-list');
    const refresh = document.getElementById('receipt-refresh');
    const error = document.getElementById('receipt-error');
    const dialog = document.getElementById('receipt-dialog');
    const events = document.getElementById('receipt-events');
    const url = new URL(location.href);
    url.searchParams.set('list', '1');
    url.searchParams.set('date', list.dataset.day);
    let saving = 0;
    let loading;
    let errorTimer;

    function showError(message) {
        error.textContent = message;
        error.hidden = false;
        clearTimeout(errorTimer);
        errorTimer = setTimeout(() => { error.hidden = true; }, 6000);
    }

    async function updateList() {
        if (saving || loading || document.hidden || dialog.open) return;
        loading = new AbortController();
        refresh.disabled = true;
        try {
            const response = await fetch(url, {signal: loading.signal, cache: 'no-store', redirect: 'error'});
            if (!response.ok) throw new Error();
            const html = await response.text();
            if (loading.signal.aborted) return;
            const focused = list.contains(document.activeElement) && document.activeElement.id;
            list.innerHTML = html;
            if (focused) document.getElementById(focused)?.focus({preventScroll: true});
        } catch (err) {
            if (err.name !== 'AbortError') showError('Не удалось обновить список. Обновите страницу.');
        } finally {
            loading = null;
            refresh.disabled = false;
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
        const history = event.target.closest('.receipt-history');
        if (history) return showHistory(history);
        const button = event.target.closest('.receipt-mark');
        if (!button || button.disabled) return;
        // Ответ старого запроса не должен затереть только что поставленную отметку.
        loading?.abort();
        saving++;
        button.disabled = true;
        const historyButton = button.closest('article').querySelector('.receipt-history');
        historyButton.disabled = true;
        const printed = button.getAttribute('aria-pressed') !== 'true';
        try {
            const response = await fetch(button.dataset.url, {
                method: 'POST', redirect: 'error', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({printed})
            });
            const result = await response.json();
            if (!response.ok || result.printed !== printed) throw new Error(result.error);
            button.setAttribute('aria-pressed', String(printed));
            for (const name of ['printed', 'pending']) {
                const count = list.querySelector('[data-count="' + name + '"]');
                count.textContent = Number(count.textContent) + ((name === 'printed') === printed ? 1 : -1);
            }
            if (!document.getElementById('print-all').checked) button.closest('article').remove();
        } catch (err) {
            showError('Не удалось сохранить отметку. Обновите список и попробуйте ещё раз.');
        } finally {
            button.disabled = false;
            historyButton.disabled = false;
            saving--;
            if (!document.getElementById('print-all').checked) updateList();
        }
    });

    refresh.addEventListener('click', updateList);
    setInterval(updateList, 60000);
})();

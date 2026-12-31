(() => {
    const panel = document.getElementById('op-results');
    const day = document.getElementById('op-day');
    const sync = document.querySelector('.op-sync');
    const refresh = document.getElementById('op-refresh');
    const clock = document.getElementById('op-time');
    const picker = window.flatpickr && flatpickr(day, {
        altInput: true, altFormat: 'd.m.Y', dateFormat: 'Y-m-d', disableMobile: true, altInputClass: 'op-date-text'
    });
    if (picker) picker.altInput.setAttribute('aria-label', day.getAttribute('aria-label'));
    const localTime = new Intl.DateTimeFormat('ru-RU', {
        timeZone: 'Asia/Novosibirsk', hour: '2-digit', minute: '2-digit', second: '2-digit'
    });
    const url = new URL(location.href);
    const selected = url.searchParams.getAll('branch_ids');
    let offset, minute, loading;
    const boxes = document.querySelectorAll('.op-branch-cb');
    boxes.forEach(box => { box.checked = selected.includes(box.value); });
    if (selected.length) dashBpOnChange('op');

    function syncClock() {
        const data = panel.querySelector('.op-main').dataset;
        const serverTime = Date.parse(data.serverTime);
        if (day.value !== data.day) {
            if (picker) picker.setDate(data.day);
            else day.value = data.day;
        }
        offset = serverTime - Date.now();
        minute = Math.floor(serverTime / 60000);
        clock.textContent = localTime.format(serverTime);
        sync.textContent = 'Обновлено в ' + clock.textContent.slice(0, 5);
    }

    async function update() {
        loading?.abort();
        const request = new AbortController();
        loading = request;
        const target = new URL(url);
        target.searchParams.set('partial', '1');
        refresh.disabled = true;
        try {
            const response = await fetch(target, {signal: request.signal, cache: 'no-store', redirect: 'error'});
            if (!response.ok) throw new Error();
            const html = await response.text();
            if (request.signal.aborted) return;
            panel.innerHTML = html;
            syncClock();
        } catch (err) {
            if (err.name !== 'AbortError') sync.textContent = 'Данные не обновлены. Повторите попытку.';
        } finally {
            if (loading === request) {
                refresh.disabled = false;
                loading = null;
            }
        }
    }

    function apply() {
        history.replaceState(null, '', url);
        update();
    }
    window.opOnBranchChange = () => {
        url.searchParams.delete('branch_ids');
        window.opBranchIds.forEach(id => url.searchParams.append('branch_ids', id));
        apply();
    };
    document.querySelector('.op-status-switch').addEventListener('change', event => {
        url.searchParams.set('status', event.target.value);
        apply();
    });
    day.addEventListener('change', () => {
        if (!day.value) return;
        url.searchParams.set('date', day.value);
        apply();
    });
    document.querySelectorAll('.op-date [data-step]').forEach(button => {
        button.addEventListener('click', () => {
            const step = Number(button.dataset.step);
            if (picker) {
                const next = new Date(picker.selectedDates[0]);
                next.setDate(next.getDate() + step);
                picker.setDate(next, true);
            } else {
                day.stepUp(step);
                day.dispatchEvent(new Event('change'));
            }
        });
    });
    document.getElementById('op-today').addEventListener('click', () => {
        url.searchParams.delete('date');
        apply();
    });
    refresh.addEventListener('click', update);
    panel.addEventListener('click', event => {
        event.target.closest('button.receipt-hour')?.focus({preventScroll: true});
    });
    function tick() {
        if (document.hidden) return;
        const now = Date.now() + offset;
        clock.textContent = localTime.format(now);
        const next = Math.floor(now / 60000);
        if (!loading && next !== minute) {
            minute = next;
            update();
        }
    }
    syncClock();
    setInterval(tick, 1000);
    document.addEventListener('visibilitychange', tick);
})();

(() => {
    'use strict';
    const $ = id => document.getElementById(id);
    const {assignments, groups, employees, branches, roles, saveUrl} = JSON.parse($('dp-data').textContent);
    const roleNames = new Map(roles);
    const employeeChoices = Object.entries(employees);
    const nameFor = role => roleNames.get(role) || role;
    const dateLabel = iso => iso.split('-').reverse().join('.');
    const factorLabel = n => '×' + String(n).replace('.', ',');
    const checkboxes = el => [...el.querySelectorAll('input[type=checkbox]')];
    const selected = el => checkboxes(el).filter(box => box.checked).map(box => box.value);
    const branchIds = () => selected($('dp-branches')).map(Number);
    const dialog = $('dp-dialog');
    let items = assignments;
    let editing = null;
    let saving = false;
    let limit = 40;

    function node(tag, text, className) {
        const element = document.createElement(tag);
        if (className) element.className = className;
        if (text != null) element.textContent = text;
        return element;
    }

    function checks(container, choices, chosen = []) {
        const fragment = document.createDocumentFragment();
        for (const [key, label] of choices) {
            const box = node('input', null, 'form-check-input');
            box.type = 'checkbox';
            box.value = key;
            box.checked = chosen.includes(String(key));
            const wrapper = node('label');
            wrapper.append(box, node('span', label));
            fragment.append(wrapper);
        }
        container.replaceChildren(fragment);
    }

    function search(container, text) {
        const query = text.trim().toLowerCase().replaceAll('ё', 'е');
        for (const label of container.querySelectorAll('label')) {
            label.hidden = !label.textContent.toLowerCase().replaceAll('ё', 'е').includes(query);
        }
    }

    function groupButtons(bar, container) {
        if (groups.some(g => g.branch_ids.length)) bar.append(node('small', 'Группы', 'text-muted align-self-center me-1'));
        for (const group of groups) {
            if (!group.branch_ids.length) continue;
            const button = node('button', group.abbr || group.name, 'btn btn-sm btn-outline-primary');
            button.type = 'button';
            button.title = 'Группа «' + group.name + '» · филиалов ' + group.branch_ids.length;
            button.dataset.ids = group.branch_ids.join(',');
            button.onclick = () => {
                const members = checkboxes(container).filter(box => group.branch_ids.includes(Number(box.value)));
                const enable = !members.every(box => box.checked);
                members.forEach(box => { box.checked = enable; });
                container.dispatchEvent(new Event('change', {bubbles:true}));
            };
            bar.append(button);
        }
    }

    function updateGroups(bar, selectedIds) {
        bar.querySelectorAll('button[data-ids]').forEach(button => {
            const on = button.dataset.ids.split(',').every(id => selectedIds.includes(Number(id)));
            button.classList.toggle('active', on);
            button.setAttribute('aria-pressed', on);
        });
    }

    const people = new Map(employeeChoices.map(([, emp]) => [emp.employee_id, emp.name]));
    const branchLabels = new Map(branches);
    for (const item of items) {
        branchLabels.set(item.branch_id, item.branch);
        if (item.employee_id) people.set(item.employee_id, item.name);
        for (const [id, name] of item.staff) if (id) people.set(id, name);
    }
    const filters = {};
    function setupFilter(key, choices) {
        const picker = $('filter-' + key);
        const list = picker.querySelector('.dp-checks');
        const summary = picker.querySelector('summary');
        const input = picker.querySelector('input[type=search]');
        filters[key] = list;
        checks(list, choices);
        if (key === 'branches') groupButtons(picker.querySelector('.dp-groups'), list);
        input.oninput = () => search(list, input.value);
        picker.querySelector('.dp-clear').onclick = () => {
            checkboxes(list).forEach(box => { box.checked = false; });
            input.value = '';
            search(list, '');
            list.dispatchEvent(new Event('change'));
        };
        picker.querySelector('.dp-done').onclick = () => { picker.open = false; };
        picker.ontoggle = () => {
            if (!picker.open) return;
            const menu = picker.querySelector('.dp-menu');
            menu.style.left = '0px';
            const excess = menu.getBoundingClientRect().right - window.innerWidth + 12;
            if (excess > 0) menu.style.left = -excess + 'px';
            input.focus({preventScroll:true});
        };
        list.onchange = () => {
            const values = selected(list);
            summary.textContent = summary.dataset.title + (values.length ? ' · ' + values.length : '');
            if (key === 'branches') updateGroups(picker, values.map(Number));
            refresh();
        };
    }
    setupFilter('branches', branchLabels);
    setupFilter('roles', roles);
    setupFilter('people', [...people].sort((a,b) => a[1].localeCompare(b[1], 'ru')));
    document.addEventListener('click', e => {
        document.querySelectorAll('.dp-picker[open]').forEach(picker => {
            if (!picker.contains(e.target)) picker.open = false;
        });
    });
    document.addEventListener('keydown', e => {
        if (e.key === 'Escape') document.querySelectorAll('.dp-picker[open]').forEach(p => { p.open = false; });
    });
    $('dp-from').onchange = $('dp-until').onchange = refresh;
    $('dp-reset').onclick = () => {
        $('dp-from').value = $('dp-until').value = '';
        document.querySelectorAll('.dp-picker .dp-clear').forEach(btn => btn.click());
    };

    function personalKeys() {
        return new Set(items.filter(r => r.employee_id).map(r => [r.day,r.branch_id,r.key].join('/')));
    }
    function inRole(item, key, personal) {
        return employees[key]?.branches.includes(item.branch_id)
            && !personal.has([item.day,item.branch_id,key].join('/'));
    }
    function filtered(personal) {
        const bids = new Set(selected(filters.branches).map(Number));
        const codes = new Set(selected(filters.roles));
        const ids = new Set(selected(filters.people).map(Number));
        const from = $('dp-from').value, until = $('dp-until').value;
        return items.filter(item => {
            if ((from && item.day < from) || (until && item.day > until)) return false;
            if (bids.size && !bids.has(item.branch_id)) return false;
            if (codes.size && !codes.has(item.role)) return false;
            if (!ids.size) return true;
            if (item.employee_id) return ids.has(item.employee_id);
            if (item.staff.some(([id]) => ids.has(id))) return true;
            if (item.locked === 'Смена закрыта') return false;
            return [...ids].some(id => inRole(item, id + ':' + item.role, personal));
        });
    }

    function render() {
        const personal = personalKeys();
        const rows = filtered(personal);
        const tbody = $('dp-table').tBodies[0];
        tbody.replaceChildren();
        $('dp-count').textContent = rows.length === items.length ? '· ' + rows.length : '· ' + rows.length + ' из ' + items.length;
        $('dp-empty').hidden = !!rows.length;
        $('dp-empty').textContent = items.length ? 'По выбранным фильтрам назначений нет.' : 'Назначений пока нет. Нажмите «Добавить», чтобы выбрать дату и сотрудников.';
        $('dp-more').hidden = rows.length <= limit;
        for (const item of rows.slice(0,limit)) {
            const tr = tbody.insertRow();
            tr.insertCell().append(node('strong', dateLabel(item.day)));
            tr.insertCell().textContent = item.branch;
            const who = tr.insertCell();
            who.append(node('strong', item.name || 'Вся роль'), node('small', nameFor(item.role)));
            if (item.staff.length && item.staff.length <= 3) {
                who.append(node('small', item.staff.map(([,name]) => name).join(', ')));
            } else if (item.staff.length) {
                const names = node('details');
                names.append(node('summary', 'В смене · ' + item.staff.length, 'small text-primary'),
                             node('small', item.staff.map(([,name]) => name).join(', ')));
                who.append(names);
            } else if (!item.employee_id && !item.locked) {
                const eligible = employeeChoices.filter(([key,emp]) => emp.role === item.role && inRole(item, key, personal));
                if (eligible.length) {
                    const names = node('details');
                    names.append(node('summary', 'Доступны для смены · ' + eligible.length, 'small text-primary'));
                    names.ontoggle = () => {
                        if (names.open && names.childElementCount === 1)
                            names.append(node('small', eligible.map(([,emp]) => emp.name).join(', ')));
                    };
                    who.append(names);
                }
            }
            tr.insertCell().append(node('span', factorLabel(item.factor), 'dp-factor'));
            tr.insertCell().textContent = ['Часы', item.multiply_km && 'км', item.multiply_orders && 'заказы'].filter(Boolean).join(', ');
            const buttons = tr.insertCell();
            buttons.className = 'text-end text-nowrap';
            if (item.locked) {
                buttons.append(node('small', item.locked));
            } else {
                for (const [label, icon, handler] of [['Изменить','pencil',() => openForm(item)], ['Удалить','trash',() => remove(item)]]) {
                    const btn = node('button', null, 'btn btn-sm btn-light ms-1');
                    btn.title = label;
                    btn.setAttribute('aria-label', label + ' · ' + describe(item));
                    btn.append(node('i', null, 'bi bi-' + icon + (icon === 'trash' ? ' text-danger' : '')));
                    btn.onclick = handler;
                    buttons.append(btn);
                }
            }
        }
    }
    function refresh() {
        limit = 40;
        $('dp-status').textContent = '';
        render();
    }
    $('dp-more').onclick = () => { limit += 40; render(); };
    function describe(item) {
        return [dateLabel(item.day), item.branch, item.name || 'Вся роль', nameFor(item.role)].join(' · ');
    }

    checks($('dp-branches'), branches);
    groupButtons($('dp-group-buttons'), $('dp-branches'));
    function updateTargets(keep) {
        const bids = branchIds();
        updateGroups($('dp-group-buttons'), bids);
        const byPerson = $('dp-by-person').checked;
        const choices = byPerson ? employeeChoices
            .filter(([,emp]) => emp.branches.some(b => bids.includes(b)))
            .map(([key,emp]) => [key, emp.name + ' · ' + nameFor(emp.role)])
            : roles.filter(([, ,active]) => active);
        const list = $('dp-targets');
        checks(list, choices, keep ? selected(list) : []);
        if (!choices.length) list.append(node('small', bids.length ? 'Нет доступных сотрудников' : 'Сначала выберите филиал или группу', 'text-muted'));
        search(list, $('dp-search').value);
        showSelection();
    }
    function showSelection() {
        const bids = branchIds(), keys = selected($('dp-targets'));
        const count = keys.reduce((sum,k) => sum + bids.filter(b => !employees[k] || employees[k].branches.includes(b)).length, 0);
        $('dp-selection').textContent = 'Филиалов выбрано — ' + bids.length + ' · Назначений — ' + count;
    }
    $('dp-branches').onchange = () => updateTargets(true);
    $('dp-clear-branches').onclick = () => {
        checkboxes($('dp-branches')).forEach(box => { box.checked = false; });
        updateTargets(false);
    };
    $('dp-targets').onchange = showSelection;
    $('dp-by-person').onchange = $('dp-by-role').onchange = () => {
        $('dp-search').value = '';
        updateTargets(false);
    };
    $('dp-search').oninput = () => search($('dp-targets'), $('dp-search').value);

    function openForm(item) {
        if (saving) return;
        editing = item;
        $('dp-form').reset();
        $('dp-error').textContent = '';
        $('dp-title').textContent = item ? 'Изменить назначение' : 'Добавить двойную оплату';
        $('dp-existing').hidden = !item;
        $('dp-day').disabled = !!item;
        $('dp-new').hidden = !!item;
        if (item) {
            $('dp-existing').textContent = describe(item);
            $('dp-day').value = item.day;
            $('dp-factor').value = String(item.factor).replace('.', ',');
            $('dp-km').checked = item.multiply_km;
            $('dp-orders').checked = item.multiply_orders;
        } else {
            const chosen = selected(filters.branches);
            checkboxes($('dp-branches')).forEach(box => { box.checked = chosen.includes(box.value); });
            if ($('dp-from').value && $('dp-from').value === $('dp-until').value) $('dp-day').value = $('dp-from').value;
            updateTargets(false);
        }
        dialog.showModal();
        dialog.querySelector('.dp-content').scrollTop = 0;
    }
    $('dp-add').onclick = () => openForm(null);
    dialog.querySelectorAll('[data-cancel]').forEach(btn => btn.onclick = () => { if (!saving) dialog.close(); });
    dialog.oncancel = e => { if (saving) e.preventDefault(); };
    function remove(item) {
        if (saving || !confirm('Удалить назначение «' + describe(item) + '»? Если есть общее правило роли, оно продолжит действовать.')) return;
        save(item, null);
    }
    $('dp-form').onsubmit = event => {
        event.preventDefault();
        save(editing, {factor: $('dp-factor').value, multiply_km: $('dp-km').checked, multiply_orders: $('dp-orders').checked});
    };
    async function save(item, rule) {
        if (saving) return;
        const keys = item ? [item.key] : selected($('dp-targets'));
        const bids = item ? [item.branch_id] : branchIds();
        if (!bids.length || !keys.length) {
            $('dp-error').textContent = 'Выберите филиалы и сотрудников или роли.';
            return;
        }
        const body = {action: !rule ? 'delete' : item ? 'edit' : 'add',
                      branch_ids: bids, day: item ? item.day : $('dp-day').value,
                      changes: Object.fromEntries(keys.map(key => [key,rule]))};
        if (item) body.previous = [item.factor, item.multiply_km, item.multiply_orders];
        saving = $('dp-save').disabled = true;
        $('dp-error').textContent = '';
        try {
            const response = await fetch(saveUrl, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
            const data = await response.json();
            if (!data.ok) {
                if (dialog.open) $('dp-error').textContent = data.error;
                else alert(data.error);
                return;
            }
            items = data.assignments;
            if (dialog.open) dialog.close();
            render();
            $('dp-status').textContent = !rule ? 'Назначение удалено.' : 'Сохранено на ' + dateLabel(body.day) + '.';
        } catch {
            const message = 'Не удалось подтвердить сохранение. Обновите страницу и проверьте список.';
            if (dialog.open) $('dp-error').textContent = message;
            else alert(message);
        } finally {
            saving = $('dp-save').disabled = false;
        }
    }
    render();
})();

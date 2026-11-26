const byId = (id) => document.getElementById(id);
const stageLinks = [...document.querySelectorAll('[data-stage]')];
let active;
let selection = null;
let selectedRow = null;
const formatter = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 3});

function text(value) {
    if (value === null || value === undefined) return '—';
    if (typeof value === 'number') return formatter.format(value);
    if (typeof value === 'boolean') return value ? '是' : '否';
    if (Array.isArray(value)) return value.map(text).join('、');
    if (typeof value === 'object') return Object.entries(value).map(([key, item]) => `${key} ${text(item)}`).join(' · ');
    return String(value);
}

function named(tag, value, css) {
    const element = document.createElement(tag);
    if (value !== undefined) element.textContent = text(value);
    if (css) element.className = css;
    return element;
}

function tableFor(records, keys, labels, select, caption) {
    const table = named('table');
    if (caption) table.createCaption().textContent = caption;
    const header = table.createTHead().insertRow();
    keys.forEach((key) => {
        const column = named('th', labels?.[key] ?? key);
        column.scope = 'col';
        header.append(column);
    });
    const rows = table.createTBody();
    records.forEach((record) => {
        const line = rows.insertRow();
        keys.forEach((key, index) => {
            const cell = line.insertCell();
            if (index === 0 && select) {
                const button = named('button', record[key], 'record-link');
                button.type = 'button';
                button.addEventListener('click', () => select(record));
                cell.append(button);
            } else {
                cell.textContent = text(record[key]);
            }
        });
    });
    return table;
}

function renderTable(target, records, labels, select) {
    target.replaceChildren();
    if (records.length === 0) {
        target.append(named('p', '当前条件下没有记录', 'empty'));
        return;
    }
    if (labels) {
        target.append(tableFor(records, Object.keys(labels), labels, select));
        return;
    }
    const groups = new Map();
    for (const record of records) {
        const fields = Object.keys(record);
        if (!fields.length) continue;
        const signature = JSON.stringify([...fields].sort());
        if (!groups.has(signature)) groups.set(signature, {fields, records: []});
        groups.get(signature).records.push(record);
    }
    for (const group of groups.values()) {
        const caption = groups.size > 1 ? `${group.records.length} 条证据` : null;
        target.append(tableFor(group.records, group.fields, null, select, caption));
    }
}

function renderMetrics(metrics) {
    const entries = Array.isArray(metrics) ? metrics.map((item) => [item.label, item.value]) : Object.entries(metrics);
    const items = entries.map(([label, value]) => {
        const item = named('div', undefined, 'kpi');
        item.append(named('dt', label), named('dd', value));
        return item;
    });
    byId('metrics').replaceChildren(...items);
}

const cents = (value) => `${formatter.format(value / 100)} 元`;

function yuanRows(records, fields) {
    return records.map((record) => {
        const row = {...record};
        fields.forEach((field) => {
            if (row[field] !== undefined && row[field] !== null) row[field] = row[field] / 100;
        });
        return row;
    });
}

const MONEY = ['期望（分）', '尾部（分）', '应计（分）'];
const YUAN_COLUMNS = {'承运商': '承运商', '票数': '票数', '期望（分）': '期望（元）', '尾部（分）': '尾部（元）', '应计（分）': '应计（元）'};
const POOL_COLUMNS = {'票数': '票数', '期望（分）': '期望（元）', '尾部（分）': '尾部（元）', '应计（分）': '应计（元）'};
const LINE_COLUMNS = {
    '运单': '运单', '归属': '归属', '申报（分）': '申报（元）', '概率': '概率', '概率依据': '概率依据',
    '期望（分）': '期望（元）', '尾部（分）': '尾部（元）', '应计（分）': '应计（元）',
    '依据': '进入依据', '凭证指纹': '凭证指纹'
};
const ADJUST_COLUMNS = {
    '运单': '运单', '类型': '类型', '上版（分）': '上版（元）', '本期（分）': '本期（元）',
    '差额（分）': '差额（元）', '本期指纹': '本期凭证'
};

function renderReserve(stage) {
    const reserve = stage?.赔付准备金;
    const panel = document.querySelector('.reserve');
    if (!panel) return;
    if (!reserve) {
        panel.hidden = true;
        return;
    }
    panel.hidden = false;
    byId('reserve-summary').textContent = `${reserve.期间} · 应计 ${cents(reserve.合计['本期应计总额（分）'])}`;
    const check = reserve.核对;
    const adjustment = reserve.重算调整;
    const items = [
        ['专项 + 共担 = 本期应计', check['等于本期应计总额'] ? '已对平' : '未对平'],
        ['逐票合计', cents(check['逐票应计合计（分）'])],
        ['不超申报', check['全部应计不超过申报'] ? '是' : '否'],
        ['本期重算', adjustment ? `${adjustment.调整笔数} 笔 · ${cents(adjustment['重算差额（分）'])}` : '—'],
        ['重复登记', reserve.重复登记?.['账本未变'] ? '不重复占用' : '需复核'],
    ];
    byId('reserve-check').replaceChildren(...items.map(([label, value]) => {
        const entry = named('li');
        entry.append(named('span', label), named('strong', value));
        return entry;
    }));
    renderTable(byId('reserve-carriers'), yuanRows(reserve.承运商专项, MONEY), YUAN_COLUMNS, null);
    renderTable(byId('reserve-pool'), yuanRows([reserve.共担池], MONEY), POOL_COLUMNS, null);
    renderTable(byId('reserve-lines'), yuanRows(reserve.逐票, ['申报（分）', ...MONEY]), LINE_COLUMNS, null);
    const rows = yuanRows(adjustment?.调整明细 ?? [], ['上版（分）', '本期（分）', '差额（分）']);
    byId('reserve-adjust-summary').textContent = adjustment
        ? `本期重算替换与冲回：${adjustment.调整笔数} 笔，差额 ${cents(adjustment['重算差额（分）'])}`
        : '本期重算替换与冲回';
    renderTable(byId('reserve-adjust'), rows, ADJUST_COLUMNS, null);
}

function renderRows() {
    const query = byId('row-filter').value.toLocaleLowerCase().trim();
    const visible = active.rows.filter((record) => Object.values(record).some((entry) => text(entry).toLocaleLowerCase().includes(query)) || !query);
    byId('row-count').textContent = `${visible.length} / ${active.rows.length} 条`;
    renderTable(byId('rows'), visible, active.columns, openRecord);
}

function openRecord(record) {
    selectedRow = record;
    selection = 'record';
    renderEvidence();
    byId('evidence-heading').focus({preventScroll:true});
    byId('evidence').scrollIntoView({block:'nearest'});
}

function renderEvidence() {
    const selected = typeof selection === 'number' ? active?.stages[selection] : null;
    stageLinks.forEach((link, index) => {
        link.setAttribute('aria-pressed', String(index === selection));
    });
    if (selection === 'record' && selectedRow) {
        byId('evidence-heading').textContent = '所选记录';
        byId('evidence-summary').textContent = '';
        const list = named('dl', undefined, 'record-details');
        Object.entries(selectedRow).forEach(([key, value]) => {
            list.append(named('dt', active.columns[key] ?? key), named('dd', value));
        });
        byId('stage-records').replaceChildren(list);
        return;
    }
    if (!selected) return;
    byId('evidence-heading').textContent = selected.title;
    byId('evidence-summary').textContent = selected.summary;
    renderTable(byId('stage-records'), selected.records || [], selected.columns);
    if (selected.errors?.length) {
        const issues = named('details');
        issues.append(named('summary', `隔离 ${selected.errors.length} 条记录`));
        const records = named('div');
        renderTable(records, selected.errors);
        issues.append(records);
        byId('stage-records').append(issues);
    }
}

function render(snapshot) {
    active = snapshot;
    selectedRow = null;
    if (typeof selection !== 'number') selection = snapshot.stages.length - 1;
    byId('run-id').textContent = snapshot.run_id;
    byId('export').disabled = false;
    renderMetrics(snapshot.metrics);
    renderReserve(snapshot.stages[snapshot.stages.length - 1]);
    renderRows();
    renderEvidence();
    const chart = byId('chart');
    chart.replaceChildren();
    drawProjectChart(chart, snapshot.series.filter(({value}) => Number.isFinite(value)).slice(0, 14), snapshot.stages);
}

async function getResult(url, options) {
    const response = await fetch(url, options);
    if (!response.ok) {
        const error = await response.json().catch(() => null);
        throw new Error(error?.message || `读取失败（${response.status}）`);
    }
    return response.json();
}

function announce(message, error = false) {
    byId('status').textContent = message;
    byId('status').classList.toggle('error', error);
}

stageLinks.forEach((link, index) => {
    link.addEventListener('click', () => {
        if (!active) return;
        selection = index;
        renderEvidence();
        byId('evidence').scrollIntoView({block:'nearest'});
        byId('evidence-heading').focus({preventScroll:true});
    });
});
byId('row-filter').addEventListener('input', () => { if (active) renderRows(); });
byId('scenario').addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = byId('submit');
    const capacity = byId('capacity').valueAsNumber;
    button.disabled = true;
    announce('正在计算');
    try {
        render(await getResult('/api/scenario', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({capacity})
        }));
        announce('方案已更新');
    } catch (error) {
        announce(error.message, true);
    } finally {
        button.disabled = false;
    }
});
byId('export').addEventListener('click', () => {
    if (!active) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(active, null, 2)], {type:'application/json'}));
    const link = named('a');
    link.href = url;
    link.download = `${document.body.dataset.project}-${active.run_id}.json`;
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
});
byId('print')?.addEventListener('click', () => window.print());

(async () => {
    try {
        render(await getResult('/api/overview'));
        announce('样例已就绪');
        byId('submit').disabled = false;
    } catch (error) {
        announce(error.message, true);
    }
})();

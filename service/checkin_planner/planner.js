'use strict';

const CAMPUSES = { ecology: '生态校区', xinhua: '新华校区' };
const DORM_ACTIONS = {
  yes: {
    label: '计划住校',
    afterArrival: '按校方指引前往住宿办理点，核对钥匙交接安排。',
    confirm: '核对本人住宿校区、分期、楼栋和入住办理方式。',
  },
  no: {
    label: '计划校外住宿',
    beforeDeparture: '核对校外住处的入住时间与交通安排。',
    afterArrival: '确认校外住处与报到校区之间的往返方式。',
  },
  undecided: {
    label: '住宿待定',
    confirm: '确认是否住校。计划住校时，查看学校公布的申请与分配方式。',
  },
};
const PARCEL_ACTIONS = {
  undecided: {
    label: '是否寄件待定',
    confirm: '决定是否提前寄件，并核对校方收件和领取安排。',
  },
  none: {
    label: '行李随身携带',
    beforeDeparture: '按所选交通方式的行李规定整理物品，常用物品放在容易拿取的位置。',
  },
  planned: {
    label: '计划寄件',
    beforeDeparture: '寄出前核对校方确认的收件校区、地址及接收时段。',
    afterCheckIn: '寄出后留存运单，通过承运商查询运输进度。',
    confirm: '确认校园是否接受提前寄达的包裹。',
  },
  'in-transit': {
    label: '包裹运输中',
    beforeDeparture: '通过承运商跟进运单，关注是否需要本人处理异常。',
    afterCheckIn: '收到校内领取通知后，按通知核对领取点、时段及取件方式。',
    confirm: '等待校内可领取通知。',
  },
  'carrier-delivered': {
    label: '承运商显示送达',
    afterCheckIn: '查看校内入库或领取通知。未收到通知时，通过校方渠道核实包裹去向。',
    confirm: '核对校内是否已完成入库并可领取。',
  },
  ready: {
    label: '已收到领取通知',
    afterCheckIn: '按领取通知的地点、时段和取件方式领取，领取后核对包裹件数。',
  },
};

function formatArrival(date, time) {
  if (typeof date !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(date)) return '';
  const parsed = new Date(`${date}T00:00:00Z`);
  if (!Number.isFinite(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== date) return '';
  const [year, month, day] = date.split('-').map(Number);
  const dayLabel = `${year}年${month}月${day}日`;
  const validTime = typeof time === 'string' && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(time);
  return validTime ? `${dayLabel} ${time}` : `${dayLabel}（时间待定）`;
}

function findOption(options, key, fallback) {
  return Object.prototype.hasOwnProperty.call(options, key) ? options[key] : fallback;
}

function buildPlan(input) {
  const arrival = formatArrival(input.date, input.time);
  const campus = findOption(CAMPUSES, input.campus, '');
  const dorm = findOption(DORM_ACTIONS, input.dorm, DORM_ACTIONS.undecided);
  const parcel = findOption(PARCEL_ACTIONS, input.parcel, PARCEL_ACTIONS.undecided);
  const beforeDeparture = [
    '找到录取通知书随附报到须知或校方公布的最新通知，出发前记下相关安排。',
    campus ? `以确认后的${campus}报到地点为终点，核对车站或机场至校区的接驳方式。`
      : '确认报到校区后，再查询车站或机场至校园的接驳方式。',
    dorm.beforeDeparture,
    parcel.beforeDeparture,
  ];
  const afterArrival = [
    '到达后按校方现场指引前往报到点，核对本人办理步骤。',
    dorm.afterArrival,
  ];
  const afterCheckIn = [
    '整理校方发放的入学提示，记下需要补办的事项及校方给出的截止时间。',
    parcel.afterCheckIn,
  ];
  const confirmations = ['核对校方公布的报到窗口、地点和材料。'];
  if (!arrival) confirmations.push('确定抵达日期和时间，并核对能否在校方报到窗口内完成办理。');
  else if (arrival.endsWith('（时间待定）')) confirmations.push('确定抵达时刻，并给到校接驳留出时间。');
  else confirmations.push('核对计划抵达时刻是否在校方报到窗口内。');
  if (!campus) confirmations.push('按录取通知书随附须知或校方渠道确认本人报到校区。');
  confirmations.push(dorm.confirm, parcel.confirm);

  return {
    summary: [arrival || '抵达待定', campus || '校区待确认', dorm.label, parcel.label],
    sections: [
      { heading: '出发前', items: beforeDeparture.filter(Boolean) },
      { heading: '到校后', items: afterArrival.filter(Boolean) },
      { heading: '办完报到后', items: afterCheckIn.filter(Boolean) },
      { heading: '待确认事项', items: confirmations.filter(Boolean) },
    ],
  };
}

function planText(plan) {
  const sections = plan.sections.map(({ heading, items }) => `${heading}\n${items.map(item => `• ${item}`).join('\n')}`);
  return ['建职新程 · 到校报到计划', plan.summary.join('｜'), ...sections, '正式报到时间、地点和材料以校方通知为准。'].join('\n\n');
}

function initialisePlanner() {
  const element = id => document.getElementById(id);
  const form = element('planner-form');
  const date = element('date');
  const time = element('time');
  const arrival = element('arrival');
  const planPanel = element('plan');
  const copyFallback = element('copy-fallback');
  const copyStatus = element('copy-status');
  let currentPlanText = '';

  function syncArrival() {
    const known = arrival.value === 'known';
    element('arrival-fields').hidden = !known;
    date.required = known;
    date.disabled = !known;
    time.disabled = !known;
  }

  function renderPlan(plan) {
    const summary = document.createElement('p');
    summary.className = 'plan-summary';
    summary.textContent = plan.summary.join(' · ');
    const parts = [summary];
    for (const [index, section] of plan.sections.entries()) {
      const group = document.createElement('section');
      group.className = index === plan.sections.length - 1 ? 'confirmations' : 'stage';
      const heading = document.createElement('h3');
      heading.textContent = section.heading;
      const list = document.createElement('ul');
      for (const item of section.items) {
        const entry = document.createElement('li');
        entry.textContent = item;
        list.appendChild(entry);
      }
      group.append(heading, list);
      parts.push(group);
    }
    planPanel.replaceChildren(...parts);
    planPanel.hidden = false;
    element('empty-state').hidden = true;
    element('actions').hidden = false;
  }

  form.addEventListener('submit', event => {
    event.preventDefault();
    const known = arrival.value === 'known';
    const plan = buildPlan({
      date: known ? date.value : '',
      time: known ? time.value : '',
      campus: element('campus').value,
      dorm: element('dorm').value,
      parcel: element('parcel').value,
    });
    currentPlanText = planText(plan);
    copyStatus.textContent = '';
    copyFallback.hidden = true;
    renderPlan(plan);
    element('result-heading').focus();
  });

  arrival.addEventListener('change', syncArrival);
  element('copy').addEventListener('click', async () => {
    if (!currentPlanText) return;
    try {
      await navigator.clipboard.writeText(currentPlanText);
      copyFallback.hidden = true;
      copyStatus.textContent = '清单已复制。';
    } catch {
      const field = element('copy-text');
      copyFallback.hidden = false;
      field.value = currentPlanText;
      field.focus();
      field.select();
      copyStatus.textContent = '已选中清单，请使用设备的复制命令。';
    }
  });
  element('print').addEventListener('click', () => window.print());

  form.reset();
  syncArrival();
  element('generate').disabled = false;
}

if (typeof document !== 'undefined') initialisePlanner();
if (typeof module !== 'undefined' && module.exports) module.exports = { buildPlan, planText };

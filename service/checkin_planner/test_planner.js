'use strict';

const assert = require('node:assert/strict');
const { test } = require('node:test');
const { buildPlan, planText } = require('./planner');

test('undecided plans provide an actionable path without inventing details', () => {
  const plan = buildPlan({});
  assert.deepEqual(plan.sections.map(section => section.heading), [
    '出发前', '到校后', '办完报到后', '待确认事项',
  ]);
  const text = planText(plan);
  assert.match(text, /抵达待定｜校区待确认｜住宿待定/);
  assert.match(text, /确认本人报到校区/);
  assert.match(text, /决定是否提前寄件/);
  assert.match(text, /正式报到时间、地点和材料以校方通知为准/);
  assert.doesNotMatch(text, /生态校区|新华校区|身份证|¥|\d+\s*元/);
});

test('the selected arrival remains a plan, and optional or invalid times stay pending', () => {
  const known = buildPlan({ date: '2028-02-29', time: '08:15', campus: 'ecology' });
  assert.equal(known.summary[0], '2028年2月29日 08:15');
  assert.match(planText(known), /确认后的生态校区报到地点/);
  assert.match(planText(known), /核对计划抵达时刻是否在校方报到窗口内/);

  const partial = buildPlan({ date: '2028-02-29', time: '26:00', campus: 'xinhua' });
  assert.equal(partial.summary[0], '2028年2月29日（时间待定）');
  assert.equal(partial.summary[1], '新华校区');
  assert.equal(buildPlan({ date: '2027-02-29', time: '08:15' }).summary[0], '抵达待定');
});

test('dorm and off-campus accommodation use distinct actions', () => {
  assert.match(planText(buildPlan({ dorm: 'yes' })), /住宿校区、分期、楼栋/);
  assert.match(planText(buildPlan({ dorm: 'no' })), /校外住处的入住时间/);
  assert.doesNotMatch(planText(buildPlan({ dorm: 'no' })), /钥匙交接/);
});

test('parcel actions distinguish tracking, campus intake and pickup', () => {
  const cases = {
    none: /行李规定/,
    planned: /校园是否接受提前寄达/,
    'in-transit': /等待校内可领取通知/,
    'carrier-delivered': /核对校内是否已完成入库并可领取/,
    ready: /按领取通知的地点、时段和取件方式领取/,
    undecided: /决定是否提前寄件/,
  };
  for (const [parcel, expected] of Object.entries(cases)) {
    assert.match(planText(buildPlan({ parcel })), expected);
  }
  assert.doesNotMatch(planText(buildPlan({ parcel: 'carrier-delivered' })), cases.ready);
});

test('only recognised campus and status values are reflected in the output', () => {
  const text = planText(buildPlan({ campus: '<img src=x>', dorm: 'constructor', parcel: '__proto__' }));
  assert.doesNotMatch(text, /<img|constructor|__proto__/);
  assert.match(text, /校区待确认｜住宿待定｜是否寄件待定/);
});

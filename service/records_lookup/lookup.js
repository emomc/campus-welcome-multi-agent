'use strict';

const STUDENT_COUNT = 33333;
const EXTRA_PARCEL_ID = STUDENT_COUNT + 1;
const SHARD_SIZE = 256;
const TIMEOUT_MS = 8000;
const RECORD_ID = /^XN-(STU|REG|ACC|PKG)-([0-9]{5})$/i;

const form = document.querySelector('#lookup-form');
const input = document.querySelector('#record-id');
const submit = document.querySelector('#submit-lookup');
const status = document.querySelector('#lookup-status');
const results = document.querySelector('#lookup-results');
let activeLookup;

function displayRecords(records) {
  const fragment = document.createDocumentFragment();

  for (const record of records) {
    const card = document.createElement('section');
    card.className = 'stage lookup-record';
    const heading = document.createElement('h3');
    heading.textContent = record['类别'];
    const fields = document.createElement('dl');

    for (const [label, value] of Object.entries(record)) {
      if (label === '类别') continue;
      const term = document.createElement('dt');
      term.textContent = label;
      const detail = document.createElement('dd');
      detail.textContent = value;
      fields.append(term, detail);
    }

    card.append(heading, fields);
    fragment.append(card);
  }

  results.replaceChildren(fragment);
}

function selectRecords(group, kind, number) {
  if (!Array.isArray(group) || group.length < 3) throw new Error('Missing record group');

  let records;
  switch (kind) {
    case 'STU': records = group; break;
    case 'REG': records = [group[0]]; break;
    case 'ACC': records = [group[1]]; break;
    case 'PKG': records = [group[number === EXTRA_PARCEL_ID ? 3 : 2]]; break;
  }

  if (!records.every(record => record && typeof record['类别'] === 'string')) {
    throw new Error('Invalid record');
  }
  return records;
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  activeLookup?.abort();
  activeLookup = undefined;
  results.replaceChildren();
  results.removeAttribute('aria-busy');

  const match = RECORD_ID.exec(input.value.trim());
  if (!match) {
    status.textContent = '请输入完整编号，例如 XN-STU-00001。';
    input.setAttribute('aria-invalid', 'true');
    input.focus();
    return;
  }

  input.removeAttribute('aria-invalid');
  const identifier = match[0].toUpperCase();
  const kind = match[1].toUpperCase();
  const digits = match[2];
  const number = Number(digits);
  const limit = kind === 'PKG' ? EXTRA_PARCEL_ID : STUDENT_COUNT;
  if (number < 1 || number > limit) {
    status.textContent = `未查到 ${identifier} 对应的记录。`;
    return;
  }

  const studentIndex = number === EXTRA_PARCEL_ID ? 0 : number - 1;
  const shard = Math.floor(studentIndex / SHARD_SIZE);
  const offset = studentIndex % SHARD_SIZE;
  const controller = new AbortController();
  activeLookup = controller;
  results.setAttribute('aria-busy', 'true');
  status.textContent = '正在读取资料…';
  const timeout = setTimeout(() => controller.abort(), TIMEOUT_MS);

  try {
    const response = await fetch(`data/${shard}.json`, { signal: controller.signal });
    if (!response.ok) throw new Error('Record data unavailable');
    const data = await response.json();
    if (activeLookup !== controller) return;
    const records = selectRecords(data[offset], kind, number);
    displayRecords(records);
    status.textContent = `${identifier} · 查到 ${records.length} 条记录。`;
  } catch (error) {
    if (activeLookup !== controller) return;
    status.textContent = error.name === 'AbortError' ? '读取资料超时，请重试。' : '暂时无法读取资料，请重试。';
  } finally {
    clearTimeout(timeout);
    if (activeLookup === controller) {
      activeLookup = undefined;
      results.removeAttribute('aria-busy');
    }
  }
});

input.addEventListener('input', () => input.removeAttribute('aria-invalid'));
submit.disabled = false;

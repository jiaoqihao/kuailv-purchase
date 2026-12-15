// This script is embedded by Desk.html for both offline and live workbenches.
const cartDialog = $('cartDialog');
let lastLive = null;
let cartSession = null;

function modeLabel() {
  document.body.classList.toggle('demo', demoMode);
  if (initial.token) $('mode').textContent = demoMode ? '离线演练 · 模拟购物车' : '本机工作台';
  $('demoToggle').hidden = initial.demoOnly;
  $('demoToggle').textContent = demoMode ? '退出演练' : '离线演练';
}

async function switchDemo(resetDemo = false) {
  if (cartDialog.open) return;
  if (demoMode && !resetDemo) {
    if (initial.demoOnly) return;
    ({plan, index} = lastLive);
    demoMode = false;
  } else {
    const sample = await api('demo', {reset: resetDemo});
    if (!demoMode) lastLive = {plan, index};
    plan = sample;
    index = 0;
    demoMode = true;
  }
  modeLabel();
  reset();
}

function money(value) {
  return '¥' + Number(value).toLocaleString('zh-CN', {minimumFractionDigits: 2, maximumFractionDigits: 4});
}

function packText(option) {
  return option.packs.map(pack => esc(pack.spec) + ' × ' + pack.count + ' 份（' +
    money(pack.price) + '/份）').join(' ＋ ');
}

function optionLabel(item, option) {
  const key = 'opt' + item.line.row;
  const checked = item.selected === option.id ? ' checked' : '';
  return '<label class="cartOption"><input type="radio" name="' + key + '" value="' +
    esc(option.id) + '" data-for-row="' + item.line.row + '"' + checked + '>' +
    '<span class="parts"><b>' + esc(option.title) + '</b>　' + esc(option.supplier) +
    (option.bought ? '<span class="tag">买过</span>' : '') +
    '<small>' + packText(option) + '</small></span>' +
    '<span class="money">' + money(option.total) + '</span></label>';
}

function selectedOption(item) {
  return item.options?.find(o => o.id === item.selected);
}

function itemHTML(item) {
  const x = item.line;
  const badges = {waiting: '待预览', reading: '正在读取', ready: '待选择', next: '加购中',
    done: '已核对', already: '已处理', review: '需核对', skipped: '已跳过'};
  const badgeClass = item.status === 'review' ? 'warn' : 'tag';
  let html = '<div class="row"><h3>' + esc(x.name) + '　' + esc(x.qty) + ' ' + esc(x.unit) + '</h3>' +
    '<span class="' + badgeClass + '">' + badges[item.status] + '</span></div>';
  if (cartSession.multi) html += '<small>' + esc(item.store.org) + ' → ' + esc(item.store.app || '待绑定') + '</small><br>';
  if (x.spec || x.order_date) {
    html += '<small>' + esc([x.order_date?.slice(0, 10), x.spec].filter(Boolean).join('　')) + '</small>';
  }
  if (item.message) html += '<p class="muted">' + esc(item.message) + '</p>';
  if (item.status === 'ready' && cartSession.phase === 'choose') {
    html += item.options.map(o => optionLabel(item, o)).join('');
    html += '<label><input type="radio" data-for-row="' + x.row + '" name="opt' +
      x.row + '" value=""' + (item.selected ? '' : ' checked') + '> 本次跳过</label>';
  } else if (selectedOption(item)) {
    const o = selectedOption(item);
    html += '<p>' + esc(o.supplier) + '　' + packText(o) + '　' + money(o.total) + '</p>';
  }
  if (item.receipt?.length) {
    html += '<div class="result">购物车回读　' + item.receipt.map(p =>
      esc(p.spec) + '　' + p.confirmed + ' / ' + p.target + ' 份').join('　·　') + '</div>';
  }
  return html;
}

function updateTotals() {
  const selected = cartSession.items.filter(i => i.status === 'ready' && selectedOption(i));
  let cost = 0;
  let remaining = 0;
  for (const item of selected) {
    for (const pack of selectedOption(item).packs) {
      const confirmed = item.receipt?.find(p => p.spec === pack.spec)?.confirmed || 0;
      const count = pack.count - confirmed;
      remaining += count;
      cost += Math.round(Number(pack.price) * 10000) * count;
    }
  }
  $('cartTotal').innerHTML = '已选 ' + selected.length + ' 项，待加 ' + remaining +
    ' 份　<strong>' + money(cost / 10000) + '</strong>';
  $('cartGo').disabled = selected.length === 0;
}

function setBusy(busy) {
  cartSession.busy = busy;
  $('closeCart').disabled = busy;
  $('cartCancel').textContent = busy ? '暂停' : '关闭';
  $('cartCancel').disabled = false;
  $('cartGo').hidden = busy;
}

function renderCart() {
  const {items} = cartSession;
  $('cartBody').innerHTML = items.map(item =>
    '<article id="purchase-' + item.line.row + '">' + itemHTML(item) + '</article>').join('');
}

function showProgress(item, label, index) {
  $('cartProgress').style.width = (index / cartSession.items.length * 100) + '%';
  $('cartStatus').textContent = label + '　' + item.line.name + '　' + (index + 1) + '/' + cartSession.items.length;
  const block = $('purchase-' + item.line.row);
  block.innerHTML = itemHTML(item);
  block.scrollIntoView({block: 'nearest'});
}

function openCart(lines, multi = false) {
  if (cartDialog.open || !initial.token || (!multi && (!lines.length || !shop().app))) return;
  const groups = multi ? plan.stores : [{...shop(), lines}];
  const items = groups.flatMap(store => store.lines.map(line => ({line, store, status: 'waiting'})));
  cartSession = {
    mode: demoMode ? 'demo' : 'usb', phase: 'start', busy: false, stopped: false,
    batch: plan.batch, items, multi
  };
  $('cartTitle').textContent = demoMode ? '演练加购' : '手机加购预览';
  $('cartStore').textContent = multi
    ? '整张清单共 ' + groups.length + ' 个门店及仓库组合，已绑定 ' + groups.filter(s=>s.app).length + ' 个'
    : shop().org + '　→　' + shop().app;
  $('cartStatus').textContent = demoMode ? '使用模拟购物车。可试选不同包装，比较总价。' :
    '请将手机停在快驴购物车。预览会核对或切换到所选门店，搜索商品并展开可见规格。';
  $('cartProgress').style.width = '0%';
  $('cartError').hidden = true;
  $('cartTotal').textContent = items.length + ' 条拟采购明细';
  $('cartGo').textContent = demoMode ? '演练搜索与比价' : '开始手机预览';
  $('cartGo').disabled = false;
  setBusy(false);
  renderCart();
  cartDialog.showModal();
  $('cartBody').scrollTop = 0;
}

async function cartCall(action, item, extra = {}) {
  const {mode, batch, multi} = cartSession;
  return api(action, {mode, batch, multi, store:item.store.key, app:item.store.app, row:item.line.row, ...extra});
}

async function previewAll() {
  const session = cartSession;
  setBusy(true);
  $('cartTotal').textContent = '正在读取商品';
  for (const [i, item] of session.items.entries()) {
    if (session.stopped) break;
    item.status = 'reading';
    showProgress(item, '预览', i);
    try {
      Object.assign(item, await cartCall('cart/preview', item));
    } catch (e) {
      item.status = 'review';
      item.message = e.message;
      session.stopped = true;
    }
    showProgress(item, '已读取', i);
    if (item.halt) session.stopped = true;
  }
  session.phase = 'choose';
  for (const item of session.items) if (item.status === 'waiting') item.status = 'skipped';
  setBusy(false);
  $('cartProgress').style.width = '100%';
  $('cartGo').textContent = demoMode ? '加入模拟购物车' : '确认加入手机购物车';
  $('cartStatus').textContent = (session.stopped ? '已暂停。' : '') +
    '请确认门店、品种与包装。常买款超出 5% 或有歧义时，默认跳过。';
  renderCart();
  $('cartBody').scrollTop = 0;
  updateTotals();
  if (!session.items.some(i => i.status === 'ready')) {
    $('cartGo').hidden = true;
    $('cartTotal').textContent = '本次没有可执行的商品';
  }
}

async function runSelected() {
  const session = cartSession;
  session.phase = 'run';
  session.stopped = false;
  setBusy(true);
  for (const item of session.items) {
    if (item.status === 'ready' && !selectedOption(item)) item.status = 'skipped';
  }
  $('cartTotal').textContent = '每次加一份并核对数量';
  renderCart();
  let activeStore = null;
  for (const [i, item] of session.items.entries()) {
    if (session.stopped) break;
    if (item.status !== 'ready') continue;
    do {
      item.status = 'next';
      showProgress(item, '正在加购', i);
      try {
        const result = await cartCall('cart/step', item, {
          ticket:item.ticket, selection:item.selected, enterStore: session.multi && activeStore !== item.store.key
        });
        activeStore = item.store.key;
        Object.assign(item, result);
        if (result.status === 'review') session.stopped = true;
      } catch (e) {
        item.status = 'review';
        item.message = '连接中断，请先在购物车核对数量，再重新预览。';
        session.stopped = true;
      }
      showProgress(item, '核对结果', i);
    } while (item.status === 'next' && !session.stopped);
  }
  session.phase = 'finished';
  for (const item of session.items) {
    if (item.status === 'next') {
      item.status = 'review';
      item.message = '中途暂停，重新预览可核对已完成的份数。';
    } else if (item.status === 'ready') {
      item.status = 'skipped';
    }
  }
  const done = session.items.filter(i => i.status === 'done');
  const left = session.items.filter(i => i.status === 'review' || i.status === 'skipped').length;
  setBusy(false);
  $('cartGo').hidden = true;
  $('cartProgress').style.width = '100%';
  $('cartStatus').textContent = session.stopped ? '已暂停，请核对购物车。' : '本轮结束，已逐项核对购物车。';
  $('cartTotal').textContent = '本次完成 ' + done.length + ' 项，待核对或跳过 ' + left + ' 项';
  renderCart();
}

function cancelCart() {
  if (cartSession.busy) {
    cartSession.stopped = true;
    $('cartCancel').textContent = '正在暂停';
    $('cartCancel').disabled = true;
    $('cartStatus').textContent = '完成当前操作后暂停';
  } else cartDialog.close();
}

$('cartBody').onchange = e => {
  const item = cartSession.items.find(i => i.line.row === +e.target.dataset.forRow);
  if (item && cartSession.phase === 'choose') {
    item.selected = e.target.value || null;
    updateTotals();
  }
};
$('cartGo').onclick = async () => {
  if (cartSession.busy) return;
  try {
    if (cartSession.phase === 'start') await previewAll();
    else if (cartSession.phase === 'choose') await runSelected();
  } catch (e) {
    setBusy(false);
    $('cartGo').hidden = true;
    $('cartError').hidden = false;
    $('cartError').textContent = e.message;
  }
};
cartDialog.oncancel = e => { e.preventDefault(); cancelCart(); };
$('cartCancel').onclick = $('closeCart').onclick = cancelCart;
$('cartBatch').onclick = () => openCart(visibleRows());
$('cartStores').onclick = () => openCart([], true);
$('demoToggle').onclick = () => switchDemo(false);
$('resetDemo').onclick = () => switchDemo(true);
modeLabel();

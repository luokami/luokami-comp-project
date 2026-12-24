// Both layouts use the original form controls, tab handlers and task stream.
(() => {
  "use strict";
  const $ = s => document.querySelector(s);
  const $$ = s => Array.from(document.querySelectorAll(s));
  const body = document.body, tabs = $(".tabs"), home = $("#page-new");
  const task = $("#startBtn"), progress = $('.tab[data-page="progress"]');
  const classicCard = home.querySelector(".card");
  const settings = "address-check.layout";
  function read(k) { try { return localStorage.getItem(k); } catch { return null; } }
  function save(k,v) { try { localStorage.setItem(k,v); } catch { /* 当前页仍可切换 */ } }
  const paths={fold:'M3 4h18v16H3zM9 4v16m7-11-3 3 3 3',plus:'M4 4h16v16H4zM12 8v8M8 12h8',activity:'M2 12h5l3-8 4 16 3-8h5',list:'M8 5h12M8 12h12M8 19h12M3 5h.5M3 12h.5M3 19h.5',book:'M5 4h15v16H5zM3 8h4M3 16h4M11 9h5M11 13h4',pin:'M20 10c0 6-8 12-8 12S4 16 4 10a8 8 0 1 1 16 0M15 10a3 3 0 1 1-6 0 3 3 0 0 1 6 0',mail:'M2 5h20v14H2zM2 6l10 7 10-7',reset:'M4 10a8 8 0 1 1 1 6M4 4v6h6',db:'M3 6a9 3 0 1 0 18 0 9 3 0 1 0-18 0M3 6v12a9 3 0 0 0 18 0V6M3 12a9 3 0 0 0 18 0',wifi:'M2 8q10-9 20 0M5 12q7-6 14 0M9 16q3-3 6 0M12 20h.1',play:'M6 4l13 8-13 8z',link:'M10 13a5 5 0 0 0 7 0l4-4a5 5 0 0 0-7-7l-2 2M14 11a5 5 0 0 0-7 0l-4 4a5 5 0 0 0 7 7l2-2'};
const icon=name=>'<svg class="ico" viewBox="0 0 24 24"><path d="'+paths[name]+'"/></svg>';

  const titles = {new:"新建核查任务",progress:"任务进度",records:"核查记录",known:"收录地址表",address:"地址取证","email-pool":"邮箱中间池"};
  const icons = {new:"plus",progress:"activity",records:"list",known:"book",address:"pin","email-pool":"mail"};
  for (const tab of $$(".tabs .tab")) {
    tab.title = titles[tab.dataset.page];
    tab.setAttribute("aria-label",tab.title);
    tab.insertAdjacentHTML("afterbegin",icon(icons[tab.dataset.page]));
  }
  tabs.setAttribute("role","navigation");
  tabs.setAttribute("aria-label","主导航");
  tabs.insertAdjacentHTML("afterbegin",'<div class="sideOnly sideBrand"><svg viewBox="0 0 36 38"><path fill="#5de0c2" d="M2 32V9l14-7v30h-5V10l-4 2v20z"/><path fill="white" d="M19 32V6l14 7v8h-5v-5l-4-2v18z"/><path stroke="#5de0c2" stroke-width="3.5" fill="none" d="m19 29 5 5 11-12"/></svg><span>地址核查</span></div><div class="sideOnly sideGroup">核查任务</div>');
  $('.tab[data-page="known"]').insertAdjacentHTML("beforebegin",'<div class="sideOnly sideGroup">地址与联系</div>');
  tabs.insertAdjacentHTML("beforeend",'<button class="sideOnly" id="sideFold" type="button">'+icon("fold")+'<span>收起侧栏</span></button>');
  tabs.insertAdjacentHTML("afterend",`
    <div class="sideOnly" id="sideShade"></div>
    <div class="sideOnly" id="sideBarTop">
      <button id="sideMenu" aria-label="展开导航" aria-expanded="false">${icon("fold")}</button>
      <span class="sideCrumb">工作台　/　</span><b id="sideTitle"></b>
      <button id="sideRunning" hidden>任务运行中</button>
    </div>`);
  home.insertAdjacentHTML("afterbegin",`
    <div class="sideOnly" id="sideSetup">
      <div class="sideRow sideHeroHead">
        <div><span class="sideKicker">VERIFICATION WORKBENCH</span><h1>新建核查任务</h1>
          <p class="sideLead">选择核查范围和数据源，设置每月租金预算与通过目标。</p></div>
        <button class="sideLink" id="sideReset">${icon('reset')}恢复默认</button>
      </div>
      <div class="sideCols"><div>
        <div class="card">
          <div class="sideRow"><h2>${icon("pin")}核查范围</h2><label class="sideToggle" title="按城市依次核查，累计通过达标时结束">多城市轮次</label></div>
          <div id="sideFields"></div>
        </div>
        <div class="card" id="sideSources">
          <div class="sideRow"><h2>${icon("db")}数据源 <small id="sideCount"></small></h2><button type="button" class="sideLink" id="sideAll">全选</button></div>
          <div id="sideFeedSlot"></div>
          <details id="sideRules"><summary>查看核查条件与采集说明</summary></details>
        </div>
        <details class="card" id="sideUrls"><summary>${icon("link")}手动房源链接 <small>可选</small></summary></details>
      </div>
      <div>
        <div class="card sideSummary">
          <div class="sideSky"><div id="skyline"></div><span>${icon("pin")}任务概览</span><h3 id="sidePlace"></h3><p id="sideRegion"></p></div>
          <div id="sidePad">
            <div>每月租金<b id="sideBudget"></b></div><div>通过目标<b id="sideGoal"></b></div>
            <div>并行工人<b id="sideWorkers"></b></div><div>已选数据源<b id="sidePicked"></b></div>
            <div id="sideNetwork"></div><div id="sideStart"></div>
            <button id="sideToProgress" class="sideLink">查看任务进度 →</button>
          </div>
        </div>
        <div class="sideFlow"><b>核查流程</b><div>挂牌与租金核对</div><div>Smarty 地址验证</div><div>AI 街景同楼比对</div><div>OpenCorporates 查重</div></div>
      </div></div>
    </div>`);
  $("#page-progress").innerHTML = '<header class="sidePageHead sideProgressHead"><div><span class="sideKicker">LIVE MONITOR</span><h1>任务进度</h1></div><div id="sideStop"></div></header><div id="sideMeta"></div>';

  // 其余页面的标题由这里统一补上（只在侧栏版显示）。
  // “核查记录”沿用原有 #recordsHeading，三击进入街景复核的手势仍绑定在它和记录页签上。
  const pageHeads = {
    known: ["VERIFIED ADDRESSES", "收录地址表", "已核查通过的地址会进入收录表并用于后续查重，也可以手动导入与批量维护。"],
    address: ["ADDRESS EVIDENCE", "地址取证", "对一个美国地址逐项取证：Smarty 地址验证、Google Maps 街景与 OpenCorporates 查重。"],
    "email-pool": ["EMAIL PIPELINE", "邮箱中间池", "整理通过记录中的邮箱与对应房源资料，统一导入对方知识库。"],
  };
  for (const [name, [kicker, title, sub]] of Object.entries(pageHeads)) {
    $("#page-" + name).insertAdjacentHTML("afterbegin",
      '<header class="sideOnly sidePageHead"><div><span class="sideKicker">' + kicker + '</span><h1>' + title +
      '</h1><p class="sidePageSub">' + sub + '</p></div></header>');
  }
  $("#page-records").insertAdjacentHTML("afterbegin",
    '<header class="sideOnly sidePageHead"><div><span class="sideKicker">RECORDS</span><div id="sideRecordsTitle"></div>' +
    '<p class="sidePageSub">按日期分组查看每条房源的结论、联系方式与核查证据；支持筛选、重试和导出。' +
    '<span class="sideScrollHint" id="recordsScrollHint" hidden>左右滑动查看全部 13 列 →</span></p></div></header>');
  const recordsHeading = $("#recordsHeading");
  const recordsHeadingHome = recordsHeading.parentElement, recordsHeadingNext = recordsHeading.nextSibling;

  // 宽表在较窄窗口里保留全部列，只做横向滚动；空间不够时才提示可以左右滑动。
  $("#sourcePanel .source-head").insertAdjacentHTML("beforeend",
    '<span class="sideScrollHint sideOnly" id="sourceScrollHint" hidden>左右滑动查看全部 →</span>');
  function syncScrollHints() {
    const source = $("#sourcePanel .source-scroll"), sourceHint = $("#sourceScrollHint");
    if (source && sourceHint) sourceHint.hidden = !(source.offsetParent !== null && source.scrollWidth > source.clientWidth + 1);
    const records = $("#recordsCard > div[style*='overflow-x']"), recordsHint = $("#recordsScrollHint");
    if (records && recordsHint) recordsHint.hidden = !(records.offsetParent !== null && records.scrollWidth > records.clientWidth + 1);
  }
  if (typeof ResizeObserver === "function") {
    for (const el of [$("#sourcePanel .source-scroll"), $("#recordsCard > div[style*='overflow-x']")]) {
      if (el) new ResizeObserver(syncScrollHints).observe(el);
    }
  }
  for (const el of [$("#sourceRows"), $("#recordsBody")]) {
    if (el) new MutationObserver(syncScrollHints).observe(el, {childList: true, subtree: true});
  }
  window.addEventListener("resize", syncScrollHints);
  requestAnimationFrame(syncScrollHints);
  let skyline='<svg viewBox="0 0 230 144" preserveAspectRatio="xMaxYMax meet" fill="none"><circle cx="168" cy="68" r="59" fill="#75dbc3" opacity=".09"/><path d="M25 139L230 83M47 143L230 97M100 145L230 109" stroke="#62afa6" opacity=".45"/>';
for(const [x,y,w,h] of [[85,86,24,70],[139,48,25,100],[198,55,35,100],[113,78,40,83],[164,23,28,127],[62,117,52,39],[142,108,57,52],[213,94,24,58]]){
skyline+='<g transform="translate('+x+' '+y+')" stroke="#71b9ae" stroke-width=".8"><path d="M0 0l'+w+' -8 13 6v'+h+'H0z" fill="#1b505c"/><path d="M'+w+' -8v'+h+'"/>';
for(let a=4;a<w;a+=5)skyline+='<path stroke="#6cacaa" d="M'+a+' '+(3-8*a/w)+'v'+h+'"/>';
for(let a=5;a<h;a+=7)skyline+='<path d="M0 '+a+'l'+w+' -8 13 6" opacity=".65"/>';skyline+='</g>'}
$('#skyline').innerHTML=skyline+'</svg>';

  const origin = [];
  const play = document.createElement("span");
  play.className = "sideOnly";
  play.innerHTML = icon("play");
  task.prepend(play);
  for (const id of ["workers","target"]) {
    const field = $("#"+id).closest(".field");
    const hint = field.querySelector("div");
    if (hint) field.title = hint.textContent;
  }
  function place(node, parent) {
    const mark = document.createComment("classic");
    node.before(mark);
    origin.push([mark,node]);
    $(parent).append(node);
  }
  function arrange() {
    const blocks = Array.from(classicCard.children);
    const feed = $("#srcGroup").parentElement;
    const business = $("#businessSearch").parentElement.parentElement;
    const scopeHint = $("#scopeRow").nextElementSibling;
    place($("#stateScope"), ".sideToggle");
    for (const id of ["state","city","target","priceMin","priceMax","workers"]) {
      const field = $("#"+id).closest(".field");
      field.dataset.sideField = id;
      place(field, "#sideFields");
    }
    place($("#scopeRow"),"#sideFields");
    place($("#cityCheckField"),"#sideFields");
    place($("#srcGroup"),"#sideFeedSlot");
    place($("#businessSearch").parentElement,"#sideFeedSlot");
    place(scopeHint,"#sideRules");
    place(feed.lastElementChild,"#sideRules");
    place(business.lastElementChild,"#sideRules");
    place(classicCard.querySelector(".note"),"#sideRules");
    place($("#listingUrls").parentElement,"#sideUrls");
    place($(".proxy-row"),"#sideNetwork");
    place(task,"#sideStart");
    place($("#taskMeta"),"#sideMeta");
    place($("#stopBtn"),"#sideStop");
    for (const el of blocks.slice(blocks.indexOf($("#progressCard")))) place(el,"#page-progress");
    // 标题脱离记录卡，成为页面级大标题；三击手势仍认这个元素。
    $("#sideRecordsTitle").appendChild(recordsHeading);
  }
  function restore() {
    for (const [mark,node] of origin.splice(0).reverse()) mark.replaceWith(node);
    recordsHeadingHome.insertBefore(recordsHeading, recordsHeadingNext);
  }
  function feeds() { return $$(".srcChk").filter(c=>!c.disabled && c.parentElement.style.display!=="none"); }
  function summary() {
    if (!body.classList.contains("sidebar")) return;
    const options = feeds(), n = options.filter(c=>c.checked).length;
    const state = $("#state"), multi = $("#stateScope").checked;
    const picked = $$(".cityChk:checked").length;
    $("#sidePlace").textContent = multi ? (picked ? picked+" 个城市" : state.value ? "全州轮次" : "待选择州") : $("#city").value || "待选择城市";
    $("#sideRegion").textContent = state.value ? state.selectedOptions[0].text.split(" / ")[0] : "核查范围尚未设置";
    $("#sideBudget").textContent = ["#priceMin","#priceMax"].map(s=>"$"+Number($(s).value).toLocaleString("en-US")).join(" – ");
    $("#sideGoal").textContent = ($("#target").value||3)+" 条";
    $("#sideWorkers").textContent = ($("#workers").value||1)+" 人";
    $("#sidePicked").textContent = n+" 个";
    $("#sideCount").textContent = "已选 "+n+" / "+options.length;
    $("#sideAll").textContent = options.length && n===options.length ? "取消全选" : "全选";
    $("#sideRunning").hidden = !task.disabled;
  }
  $("#sideAll").onclick = () => {
    const items = feeds(), on = items.some(c=>!c.checked);
    items.forEach(c=>c.checked=on);
    summary();
  };
  $("#sideReset").onclick = () => {
    if (!confirm("恢复新建任务的默认设置并清空手动链接？已运行的任务不受影响。")) return;
    $("#state").value = "";
    $("#state").onchange();
    $("#stateScope").checked = false;
    $("#stateScope").onchange();
    for (const input of $$("#page-new input, #listingUrls")) {
      if (input.type==="checkbox") input.checked=input.defaultChecked;
      else input.value=input.defaultValue;
    }
    summary();
  };
  function menu(on) {
    body.classList.toggle("sideOpen",on);
    $("#sideMenu").setAttribute("aria-expanded",String(on));
  }
  function fold(on) {
    body.classList.toggle("sideNarrow",on);
    const btn=$("#sideFold");
    btn.title = on ? "展开侧栏" : "收起侧栏";
    btn.setAttribute("aria-label",btn.title);
    btn.setAttribute("aria-expanded",String(!on));
  }
  function setLayout(side) {
    if (side===body.classList.contains("sidebar")) return;
    menu(false);
    if (side) arrange();
    else {
      if (progress.classList.contains("active")) $('.tab[data-page="new"]').click();
      restore();
    }
    progress.hidden = !side;
    body.classList.toggle("sidebar",side);
    save(settings,side?"sidebar":"classic");
    $("#sideTitle").textContent = titles[$(".tab.active").dataset.page];
    // 同源 iframe 里的邮箱中间池也跟随侧栏主题；加载时它自己会按父页面状态补 class。
    try {
      const frame = $("#emailPoolFrame");
      if (frame && frame.contentDocument?.body) frame.contentDocument.body.classList.toggle("sidebarTheme", side);
    } catch { /* 加载完成后由 iframe 自己按父页面状态设置 */ }
    if (side && task.disabled && home.classList.contains("active")) progress.click();
    summary();
  }
  // 两版只认同一个品牌区的连续五击。导航、标题三击和其他点击独立计数。
  const brand = $(".sideBrand"), title = $(".hero h1"), logo = $(".hero .icon");
  let lastBrand = null, hits = 0, firstTap = 0;
  document.addEventListener("click", event => {
    const side = body.classList.contains("sidebar");
    const area = side ? brand : title;
    const now = performance.now();
    if (event.button !== 0 || !(area.contains(event.target) || (!side && logo.contains(event.target)))) {
      hits = 0;
      return;
    }
    if (!hits || lastBrand !== area || now - firstTap > 2200) {
      hits = 0;
      lastBrand = area;
      firstTap = now;
    }
    if (++hits === 5) {
      hits = 0;
      setLayout(!side);
    }
  }, true);
  $("#sideFold").onclick=()=>{
    if (matchMedia("(max-width:760px)").matches) return menu(false);
    fold(!body.classList.contains("sideNarrow"));
    save(settings+".compact",body.classList.contains("sideNarrow")?"1":"0");
  };
  $("#sideMenu").onclick=()=>menu(true);
  $("#sideShade").onclick=()=>menu(false);
  document.addEventListener("keydown",e=>{if (e.key==="Escape") menu(false);});
  $("#sideToProgress").onclick=$("#sideRunning").onclick=()=>progress.click();
  tabs.addEventListener("click",e=>{
    const t=e.target.closest(".tab");
    if (!t || !body.classList.contains("sidebar")) return;
    $("#sideTitle").textContent=titles[t.dataset.page];
    menu(false);
    window.scrollTo(0,0);
  });
  home.addEventListener("input",summary);
  home.addEventListener("change",summary);
  new MutationObserver(summary).observe($("#cityPickHint"),{childList:true});
  new MutationObserver(summary).observe($("#srcGroup"),{subtree:true,attributes:true,attributeFilter:["style","disabled"]});
  new MutationObserver(()=>{
    summary();
    if (task.disabled && home.classList.contains("active") && body.classList.contains("sidebar")) progress.click();
  }).observe(task,{attributes:true,attributeFilter:["disabled"]});
  fold(read(settings+".compact")==="1");
  if (read(settings)==="sidebar") setLayout(true);
})();

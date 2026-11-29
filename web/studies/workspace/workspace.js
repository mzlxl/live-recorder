const concepts = {
  a1: ['原生工具', '雾白总览', '在一屏看录制波形、最近录音和转写进度。'],
  a2: ['原生工具', '银灰收件箱', '在左侧搜索录音，右侧随选择切换详情。'],
  b1: ['音频工作站', '石墨多轨', '把三场录音放在同一时间轴，点选音轨查看详情。'],
  b2: ['音频工作站', '午夜监听', '用频谱和电平监看现场，从事件列表跟进转写。'],
  c1: ['文档应用', '纸白手记', '打开就是正文，沿页边的段落目录阅读。'],
  c2: ['文档应用', '苔绿索引', '按文稿状态浏览卡片，直接打开原文或进度。']
};
const items = {
  live: {title:'早间声音现场', time:'10:00', duration:'18:42', state:'录制中', cls:'rec', action:'录制详情'},
  queue: {title:'沿河散步', time:'09:35', duration:'16:00', state:'转写中', cls:'work', action:'查看进度'},
  doc: {title:'城市的底噪', time:'09:00', duration:'23:08', state:'文稿就绪', cls:'done', action:'阅读文稿'}
};
const paragraphs = [
  {at:'00:00', title:'走进老街', lines:[['00:00','早上七点，街口的修车铺已经开了门。'],['00:08','打气筒一起一落，远处有一辆自行车从石板路上经过。']]},
  {at:'00:21', title:'让声音留下来', lines:[['00:21','采访结束后，我习惯把录音再开一会儿。'],['00:29','等大家忘了话筒还在，屋子里原本的声音就回来了。']]}
];
const icons={overview:'<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',mic:'<rect x="9" y="2" width="6" height="13" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V22m-4 0h8"/>',book:'<path d="M4 4h14a2 2 0 0 1 2 2v14H6a2 2 0 0 1-2-2V4Zm0 12h16M8 8h7"/>',clock:'<circle cx="12" cy="12" r="9"/><path d="M12 6v6l4 2"/>',search:'<circle cx="10" cy="10" r="6.5"/><path d="m15 15 5 5"/>',local:'<rect x="3" y="4" width="18" height="13" rx="2"/><path d="M9 21h6m-3-4v4"/>',wave:'<path d="M2 12h3l2-7 4 14 3-16 3 14 2-5h3"/>',arrow:'<path d="M5 12h14m-5-5 5 5-5 5"/>'};
const icon=k=>'<svg class="ico" aria-hidden="true" viewBox="0 0 24 24">'+icons[k]+'</svg>';
const brand=()=>'<span class="brand"><span aria-hidden="true" class="mark"><i></i><i></i><i></i></span>声序</span>';
const flag=k=>'<span class="flag '+items[k].cls+'">'+items[k].state+'</span>';
const action=(k,label=items[k].action,cls='link')=>'<button class="'+cls+'" data-open="'+k+'">'+label+icon('arrow')+'</button>';
const sub=s=>'<p class="sub">'+s+'</p>';
const bar=()=>'<div class="progressbar" role="progressbar" aria-label="转写进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="62"><i></i></div>';
const clock=()=>'<div class="clock">00:18:42</div>';
const buttons=()=>'<div class="format" role="group" aria-label="文稿显示方式"><button data-fmt="p" aria-pressed="true">段落</button><button data-fmt="s" aria-pressed="false">逐句</button></div>';
const nav=(s,end='<span class="micro">11 月 29 日 · 周日</span>')=>'<header class="navhead">'+brand()+'<span class="path">'+s+'</span>'+end+'</header>';
function wave(seed=1) {
  let d='';
  for(let i=0;i<208;i++){const t=i/208;const env=.15+.85*Math.pow(Math.abs(Math.sin(t*13+seed)*Math.cos(t*7-seed*.4)),.7);const noise=Math.sin((i+seed)*314.173)*978.21;const h=2+44*env*(.18+.82*(noise-Math.floor(noise)));d+='M'+(i*4+2)+' '+(50-h).toFixed(1)+'v'+(2*h).toFixed(1)}
  return '<svg class="wave" aria-hidden="true" viewBox="0 0 832 100" preserveAspectRatio="none"><path d="M0 50H832" fill="none" stroke="currentColor" stroke-opacity=".25"/><path fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" d="'+d+'"/></svg>'
}
function rows(keys){return keys.map(k=>{const x=items[k];return '<div class="row"><span class="iconbox">'+icon(k==='doc'?'book':k==='queue'?'clock':'mic')+'</span><div><h3>'+x.title+'</h3>'+sub(x.time+' 开始 · '+x.duration)+'</div>'+flag(k)+action(k)+'</div>'}).join('')}
function queueCard(){return '<section class="panel q-card"><div class="unit-head"><h2>转写队列</h2><span class="micro">1 项</span></div><h3>沿河散步</h3>'+bar()+'<div class="between"><span class="sub">已处理 09:55 / 16:00</span><span class="pct">62%</span></div>'+action('queue')+'</section>'}
function a1(){return '<div class="a1 bounds"><aside class="rail">'+brand()+'<nav class="rail-nav" aria-label="总览导航"><a href="#a1" aria-current="page">'+icon('overview')+'录制总览</a><button data-open="list">'+icon('wave')+'录音与文稿</button></nav><span class="rail-foot">'+icon('local')+'本地工作空间</span></aside><div class="workspace"><div class="topline"><span class="path">工作空间 / 总览</span><span class="micro">11 月 29 日 · 周日</span></div><h1 class="a1-top">录制总览</h1><section class="hero-signal"><div class="between"><div>'+flag('live')+'<h2>早间声音现场</h2></div>'+clock()+'</div><div class="signal">'+wave(2)+'</div><div class="ruler"><span>10:00</span><span>10:06</span><span>10:12</span><span>10:18</span></div></section><div class="a1-bottom"><section class="panel"><div class="unit-head"><h2>最近录音</h2><span class="micro">2 条</span></div>'+rows(['queue','doc'])+'</section>'+queueCard()+'</div></div></div>'}
const app=document.querySelector('#app'), dialog=document.querySelector('#detail');
let selected='live';
function selectedBody(k){
 const x=items[k];let content='';
 if(k==='live')content=clock()+'<div class="signal">'+wave(3)+'</div>'+sub('10:00 开始 · 抖音直播 · 单声道');
 if(k==='queue')content='<div class="q-card">'+bar()+'<div class="between"><span class="sub">已处理 09:55 / 16:00</span><span class="pct">62%</span></div></div>'+action(k);
 if(k==='doc')content=sub(paragraphs[0].lines.map(l=>l[1]).join(''))+action(k);
 return flag(k)+'<h2>'+x.title+'</h2>'+content
}
function messages(query=''){
 return Object.keys(items).filter(k=>items[k].title.includes(query.trim())||items[k].state.includes(query.trim())).map(k=>'<button class="message" data-select="'+k+'" aria-pressed="'+(k===selected)+'"><span class="between">'+flag(k)+'<time class="micro">'+items[k].time+'</time></span><strong>'+items[k].title+'</strong><small>'+items[k].duration+' · 抖音直播</small></button>').join('')
}
function a2(){return '<div class="a2 bounds">'+nav('录音资料库')+'<section class="mailwin"><div class="mailbar between"><h1>录音收件箱</h1><label class="searchbox">'+icon('search')+'<input type="search" placeholder="搜索录音" aria-label="搜索录音"></label></div><div class="mailbody"><div class="messages"><p class="cap">今天 · 3 条录音</p><div id="msglist">'+messages()+'</div></div><section class="mailnote">'+selectedBody('live')+'</section></div></section></div>'}
const tracks={live:[75,23.375,'#f2ad82'],queue:[43.75,20,'#9bb6e8'],doc:[0,28.92,'#9dc9bc']};
function b1(){const lanes=Object.keys(tracks).map((k,i)=>{const [start,len,color]=tracks[k];return '<div class="lane"><div class="lane-name"><h3>'+items[k].title+'</h3>'+flag(k)+'</div><div class="lane-grid"><button class="clip" style="--start:'+start+'%;--len:'+len+'%;--clip:'+color+'" aria-label="选择'+items[k].title+'" data-track="'+k+'" aria-pressed="'+(i===0)+'">'+wave(i+2)+'</button></div></div>'}).join('');return '<div class="b1 bounds">'+nav('音轨工作区','<span class="micro">10:18:42</span>')+'<div class="b-title between"><h1>录制时间线</h1><span class="micro">09:00 — 10:20</span></div><section class="console" aria-label="三条录音时间轨"><div class="lane"><div class="lane-name micro">录音轨道</div><div class="timeline-scale"><span>09:00</span><span>09:20</span><span>09:40</span><span>10:00</span><span>10:20</span></div></div>'+lanes+'</section><div class="b-grid"><section class="panel inspect">'+inspect('live')+'</section>'+queueCard()+'</div></div>'}
function inspect(k){const x=items[k];return '<div class="between"><span class="cap">选中音轨</span>'+flag(k)+'</div><h2>'+x.title+'</h2>'+sub(x.time+' 开始 · 抖音直播')+(k==='live'?clock():action(k))}
function spectrum(){let s='';for(let i=0;i<72;i++){const h=9+69*Math.exp(-Math.pow((i-18)/25,2))+10*Math.sin(i*.78)+6*Math.cos(i*1.92);s+='<i style="--h:'+Math.max(5,h).toFixed(1)+'%"></i>'}return '<div class="spectrum" aria-hidden="true">'+s+'</div><div class="ruler"><span>40 Hz</span><span>250 Hz</span><span>1 kHz</span><span>4 kHz</span><span>16 kHz</span></div>'}
function b2(){return '<div class="b2 bounds">'+nav('现场监听','<span class="micro">10:18:42</span>')+'<div class="b-title between"><h1>监听面板</h1>'+flag('live')+'</div><div class="bridge"><section class="panel"><div class="between"><h2>输入频谱</h2><span class="micro">单声道</span></div>'+spectrum()+'</section><section class="panel"><div class="between"><h2>早间声音现场</h2><span class="micro">CH 01</span></div><div class="meter-body"><div><span class="cap">录制时长</span>'+clock()+sub('峰值 −9 dBFS')+'</div><div class="inline"><div class="meter" aria-hidden="true"></div><div class="meter-scale"><span>0</span><span>−12</span><span>−24</span><span>−48</span></div></div></div></section></div><section class="panel log"><div class="unit-head"><h2>录制事件</h2><span class="micro">今天</span></div>'+[['live','10:00','已开始录制'],['queue','09:51','已进入转写'],['doc','09:23','已结束录制']].map(([k,t,s])=>'<div class="logrow"><time>'+t+'</time>'+flag(k)+'<span>'+items[k].title+' · '+s+'</span>'+action(k)+'</div>').join('')+'</section></div>'}
function passages(fmt){return paragraphs.map((p,i)=>'<section data-passage="'+i+'" tabindex="-1"><h3><time>'+p.at+'</time>'+p.title+'</h3>'+(fmt==='s'?p.lines.map(l=>'<div class="sentence"><time>'+l[0]+'</time><p>'+l[1]+'</p></div>').join(''):'<p>'+p.lines.map(l=>l[1]).join('')+'</p>')+'</section>').join('')}
function reader(){return '<div class="read-tools"><span class="cap">文稿节选</span>'+buttons()+'</div><div class="passages">'+passages('p')+'</div>'}
function c1(){return '<div class="c1 bounds">'+nav('录音与文稿',action('list','全部录音','link'))+'<div class="folio"><aside class="margin-notes"><p class="cap">本文目录</p>'+paragraphs.map((p,i)=>'<button data-part="'+i+'">'+p.title+'</button>').join('')+'<div class="live-note"><p class="cap">后台任务</p>'+flag('live')+sub('早间声音现场')+action('queue','转写进度 62%')+'</div></aside><article class="essay">'+flag('doc')+'<h1>城市的底噪</h1><p class="dek">11 月 29 日录制于抖音直播</p><p class="micro">09:00 开始　/　时长 23:08</p>'+reader()+'</article></div></div>'}
function c2(){return '<div class="c2 bounds">'+nav('录音资料库')+'<div class="c2-title between"><h1>文稿索引</h1><span class="micro">11 月 29 日</span></div><section class="shelf"><article class="book">'+flag('doc')+'<h2>城市的底噪</h2>'+sub(paragraphs[0].lines[0][1])+action('doc')+'</article><article class="book">'+flag('queue')+'<h2>沿河散步</h2>'+bar()+'<span class="sub">62% · 已处理至 09:55</span>'+action('queue')+'</article><article class="book">'+flag('live')+'<h2>早间声音现场</h2>'+clock()+action('live')+'</article></section><section class="index"><div class="between"><h2>全部录音</h2><label><span class="sr">按状态筛选</span><select class="filter"><option value="all">全部状态</option><option value="doc">文稿就绪</option><option value="queue">转写中</option><option value="live">录制中</option></select></label></div><div id="indexrows">'+rows(Object.keys(items))+'</div></section></div>'}
function showDetail(k){
 const isList=k==='list';let content='';
 if(isList)content=rows(Object.keys(items));
 else if(k==='doc')content=reader();else if(k==='live')content=clock()+sub('10:00 开始 · 抖音直播 · 单声道');
 else content=bar()+'<div class="between"><span class="sub">已处理 09:55 / 16:00</span><span class="pct">62%</span></div><ol class="stage"><li>已保存录音</li><li><strong>正在识别语音</strong></li><li>等待生成分段文稿</li></ol>';
 document.querySelector('#dialog-body').innerHTML='<div class="dialog-head">'+(isList?'':flag(k))+'<h2 id="dialog-title">'+(isList?'全部录音':items[k].title)+'</h2>'+(!isList&&k!=='live'?sub(items[k].time+' 开始 · '+items[k].duration):'')+'</div>'+content;
 if(!dialog.open)dialog.showModal();dialog.querySelector('.dismiss').focus();dialog.scrollTop=0
}
function gallery(){return '<div class="gallery"><h1>工作台设计选样</h1>'+['a','b','c'].map(group=>'<section><h2>'+concepts[group+'1'][0]+'</h2><div class="gallery-row">'+[group+'1',group+'2'].map(k=>'<a class="gallery-link" href="#'+k+'"><img src="'+k+'.webp" alt="'+concepts[k][1]+'工作台全貌"><h3><small>'+k.toUpperCase()+'</small>'+concepts[k][1]+icon('arrow')+'</h3><p>'+concepts[k][2]+'</p></a>').join('')+'</div></section>').join('')+'</div>'}
const renderers={a1,a2,b1,b2,c1,c2};
function render(){
 const k=location.hash.slice(1);if(dialog.open)dialog.close();selected='live';const valid=Object.hasOwn(renderers,k);
 if(valid){document.body.dataset.code=k;app.innerHTML=renderers[k]()}else{delete document.body.dataset.code;app.innerHTML=gallery()}
 document.querySelector('#switcher').innerHTML=valid?'<a class="back" href="#">← 六套对照</a><div class="selector"><label><span class="sr">切换设计</span><select id="choose">'+Object.keys(concepts).map(n=>'<option value="'+n+'" '+(n===k?'selected':'')+'>'+n.toUpperCase()+' '+concepts[n][1]+'</option>').join('')+'</select></label><span>示例数据</span></div>':'<strong>声序 / 设计预览</strong><span>示例数据</span>';document.title=(valid?concepts[k][1]:'六套工作台')+' · 声序';window.scrollTo(0,0)
}
document.addEventListener('click',e=>{
 const b=e.target.closest('button');if(!b){if(e.target===dialog){const r=dialog.getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)dialog.close()}return}
 if(b.classList.contains('dismiss')){dialog.close();return}
 if(b.dataset.open){showDetail(b.dataset.open);return}
 if(b.dataset.fmt){const root=b.closest('.essay,#dialog-body');root.querySelectorAll('[data-fmt]').forEach(n=>n.setAttribute('aria-pressed',String(b===n)));root.querySelector('.passages').innerHTML=passages(b.dataset.fmt);return}
 if(b.dataset.part!==undefined){document.querySelectorAll('.essay [data-passage]')[Number(b.dataset.part)].focus();return}
 if(b.dataset.track){document.querySelectorAll('[data-track]').forEach(n=>n.setAttribute('aria-pressed',String(n===b)));document.querySelector('.inspect').innerHTML=inspect(b.dataset.track);return}
 if(b.dataset.select){selected=b.dataset.select;document.querySelectorAll('[data-select]').forEach(n=>n.setAttribute('aria-pressed',String(n===b)));document.querySelector('.mailnote').innerHTML=selectedBody(selected)}
});
document.addEventListener('input',e=>{if(e.target.type!=='search')return;const q=e.target.value.trim();const hits=Object.keys(items).filter(k=>items[k].title.includes(q)||items[k].state.includes(q));if(!hits.includes(selected))selected=hits[0]||'live';document.querySelector('#msglist').innerHTML=messages(q)||'<p class="empty">没有匹配的录音</p>';document.querySelector('.messages .cap').textContent='今天 · '+hits.length+' 条录音';document.querySelector('.mailnote').innerHTML=hits.length?selectedBody(selected):'<p class="empty">可按录音名称或状态搜索。</p>'});
document.addEventListener('change',e=>{if(e.target.id==='choose')location.hash=e.target.value;if(e.target.classList.contains('filter'))document.querySelector('#indexrows').innerHTML=rows(e.target.value==='all'?Object.keys(items):[e.target.value])});
window.addEventListener('hashchange',render);render();

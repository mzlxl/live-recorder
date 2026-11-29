// Portal navigation and presentation share the recording demo's model and playback controls.
window.portalDesign = (() => {
  const pages = {home:'首页',live:'录制现场',tasks:'任务管理',lib:'录音与文稿'};
  const names = {p1:'极光直播台',p2:'声序频道'};
  const finder = document.querySelector('#finder');
  let page = 'home', highlighted = '';
  const route = (key, filter='') => '#'+scheme+'/'+key+(filter?'/'+filter:'');
  const link = (key,label,cls='',filter='') => '<a class="'+cls+'" href="'+route(key,filter)+'">'+label+'</a>';
  const liveJobs = () => model.jobs.filter(j=>j.state==='live'||j.state==='paused');
  const group = state => model.jobs.filter(j=>j.state===state);
  const sub = label => '<span class="meta">'+label+'</span>';
  const mark = '<span class="p-mark" aria-hidden="true"><i></i><i></i><i></i><i></i></span>';
  const searchIcon = '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5"/><path d="m15.3 15.3 5 5"/></svg>';
  const keyHint = /Mac|iPad|iPhone/.test(navigator.platform)?'⌘ K':'Ctrl K';

  function channelMenu() {
    const docs=group('done');
    return '<div class="channel-menu"><div><h2>按状态浏览</h2>'+
      [['all','全部录音',model.jobs.length],['asr','正在转写',group('asr').length],['done','文稿就绪',docs.length]].map(([id,s,n])=>link('lib','<span>'+s+'</span><b>'+n+'</b>','quicklink',id)).join('')+
      '</div><div><h2>最近文稿</h2>'+ (docs.slice(0,2).map(j=>'<button class="quicklink" data-act="open" data-id="'+j.id+'">'+esc(task(j.task).name)+ic('arrow')+'</button>').join('')||sub('还没有完成的文稿'))+'</div></div>';
  }
  function navigation() {
    return '<nav class="channels" aria-label="门户频道">'+Object.entries(pages).map(([id,label])=>{
      const a='<a class="channel" href="'+route(id)+'" '+(page===id?'aria-current="page"':'')+'>'+label+'</a>';
      return id==='lib'?'<div class="lib-channel">'+a+'<details class="channel-picker"><summary aria-label="展开文稿快捷导航"><span aria-hidden="true">⌄</span></summary>'+channelMenu()+'</details></div>':a;
    }).join('')+'</nav>';
  }
  function masthead() {
    const logo=link('home',mark+'<strong>声序</strong>','portal-brand');
    const find='<button class="search-open" type="button" data-find aria-label="全站搜索">'+searchIcon+'<span>全站搜索</span><kbd>'+keyHint+'</kbd></button>';
    const actions='<div class="mast-actions">'+find+btn('new','新建任务','new-task','plus')+'</div>';
    return '<header class="mast '+scheme+'"><div class="mast-inner">'+logo+(scheme==='p1'?navigation():'<time class="mast-date">'+today()+'</time>')+actions+'</div>'+
      (scheme==='p2'?'<div class="nav-band"><div class="band-inner">'+navigation()+'<span class="on-air">'+liveJobs().length+' 路现场</span></div></div>':'')+'</header>';
  }
  function pulseHero(){
    const j=liveJobs()[0];
    return '<section class="signal-hero"><div class="hero-wrap"><div class="hero-copy"><p class="broadcast"><i></i>'+(j?'录制现场':'录制频道')+'</p><h1>'+esc(j?task(j.task).name:'录制现场')+'</h1><p class="hero-meta">'+(j?'抖音直播<span>／</span>'+statuses[j.state]+' <b>'+ticker(j)+'</b>':'当前没有录制中的任务')+'</p>'+
      (j?btn('open','进入现场','hero-cta','radio',j.id):link('tasks','选择任务 '+ic('arrow'),'hero-cta'))+'</div></div></section>';
  }
  function magazineHero(){
    const doc=group('done')[0];
    return '<section class="mag-hero"><div class="mag-inner"><div class="mag-copy"><p class="editor-label"><span></span>最新文稿</p><h1>'+esc(doc?task(doc.task).name:'文稿资料库')+'</h1><p class="story-line">'+(doc?excerpt.paragraphs[0].lines[0].text:'录音转写完成后，最新内容会展示在这里。')+'</p>'+
      (doc?btn('open','阅读并回听','hero-cta','book',doc.id):link('lib','打开录音库','hero-cta'))+'</div></div></section>';
  }
  function metricLinks(){
    const entries=[['live','正在录制',liveJobs().length,'路','radio',''],['lib','转写队列',group('asr').length,'项','wave','asr'],['lib','可读文稿',group('done').length,'份','book','done']];
    return '<div class="metrics"><div>'+entries.map(([dest,title,n,u,icon,f])=>link(dest,ic(icon)+'<span>'+title+'</span><b>'+n+'</b><small>'+u+'</small>'+ic('arrow'),'metric',f)).join('')+'</div></div>';
  }
  function sectionHead(title,dest,label,filter=''){return '<div class="section-head"><h2>'+title+'</h2>'+link(dest,label+' ↗','see',filter)+'</div>'}
  function recentRows(jobs){
    return jobs.map(j=>'<button class="recent" data-act="open" data-id="'+j.id+'">'+glyph(task(j.task))+'<span class="recent-title"><strong>'+esc(task(j.task).name)+'</strong>'+sub(when(j.at))+'</span>'+flag(j.state)+ic('arrow')+'</button>').join('')||'<p class="empty">暂无录音</p>';
  }
  function liveBlock(j){
    return '<article class="live-card"><div class="between">'+flag(j.state)+'<time class="meta">'+tm(j.at)+' 开始</time></div><h3>'+esc(task(j.task).name)+'</h3><div class="live-time">'+ticker(j)+'</div>'+controls(j)+'</article>';
  }
  function asrCard(j){
    return '<article class="asr-card"><div class="between"><strong>'+esc(task(j.task).name)+'</strong>'+flag('asr')+'</div>'+progress(j)+btn('open','查看进度','actionlink','arrow',j.id)+'</article>';
  }
  function home(){
    const dark=scheme==='p1',asr=group('asr');
    return '<main>'+ (dark?pulseHero():magazineHero())+metricLinks()+'<div class="portal-pad home-grid"><section>'+sectionHead(dark?'最近录音':'最新收录','lib','全部录音')+
      recentRows(model.jobs.slice(0,4))+'</section><section>'+sectionHead(dark?'转写动态':'录制现场',dark?'lib':'live',dark?'查看队列':'查看现场',dark?'asr':'')+
      (dark?(asr[0]?asrCard(asr[0]):sub('所有转写均已处理完成')):(liveJobs()[0]?liveBlock(liveJobs()[0]):link('tasks','选择录制任务','actionlink')))+'</section></div></main>';
  }
  function channelTitle(title,meta){return '<div class="page-intro"><p>'+link('home','首页')+'　/　'+title+'</p><h1>'+title+'</h1>'+sub(meta)+'</div>'}
  function live(){
    const active=liveJobs(),asr=group('asr');
    return '<main class="portal-pad channel-page">'+channelTitle('录制现场',active.length+' 路现场 · '+asr.length+' 项转写')+'<div class="live-grid"><section><h2>正在录制</h2>'+
      (active.map(liveBlock).join('')||'<div class="zero">当前没有录制中的任务　'+link('tasks','去任务管理 →','see')+'</div>')+'</section><section><h2>转写队列</h2>'+
      (asr.map(asrCard).join('')||'<p class="zero">队列已清空</p>')+'</section></div></main>';
  }
  function tasksPage(){
    return '<main class="portal-pad channel-page">'+channelTitle('任务管理',model.tasks.length+' 个任务 · 本地模拟')+'<div class="task-table">'+model.tasks.map(t=>{
      const j=capture(t.id);
      return '<article class="p-task" tabindex="-1" data-task-row="'+t.id+'">'+glyph(t)+'<div class="task-label"><strong>'+esc(t.name)+'</strong>'+sub(schedule(t))+'</div>'+
        flag(j?j.state:t.enable?'idle':'off')+'<div class="task-buttons">'+btn('edit','设置','button','tune',t.id)+(j?btn('open','现场控制','button main','radio',j.id):t.enable?btn('start','开始录制','button main','mic',t.id):btn('toggle','启用任务','button','check',t.id))+'</div></article>';
    }).join('')+'</div></main>';
  }
  function render(){
    const openMenu=document.querySelector('.channel-picker')?.open;
    frame.innerHTML=masthead()+(page==='home'?home():page==='live'?live():page==='tasks'?tasksPage():library());
    if(openMenu)frame.querySelector('.channel-picker').open=true;
  }
  function enter(){
    const [variant,section,filter]=location.hash.slice(1).split('/');
    const nextTheme=variant==='p2'?'p2':'p1',changed=scheme!==nextTheme;
    if(sheet.open)sheet.close();if(finder.open)finder.close();
    stopAudio();clearTimeout(noticeTimer);$('#notice').replaceChildren();
    const retainQuery=!changed&&page==='lib'&&section==='lib';
    scheme=nextTheme;page=Object.hasOwn(pages,section)?section:'home';view=page;
    if(changed){model=load();save();picked=model.tasks[0].id;jobPick='';mode='p'}
    libFilter=['asr','done','live','paused'].includes(filter)?filter:'all';if(!retainQuery)libQuery='';
    document.body.dataset.scheme=scheme;document.title=names[scheme]+' · '+pages[page]+' · 声序';
    document.querySelectorAll('[data-theme]').forEach(a=>{a.href='#'+a.dataset.theme+'/'+page+(filter?'/'+filter:'');if(a.dataset.theme===scheme)a.setAttribute('aria-current','true');else a.removeAttribute('aria-current')});
    const menu=frame.querySelector('.channel-picker');if(menu)menu.open=false;
    draw();tick();window.scrollTo(0,0);
    if(highlighted&&page==='tasks'){focusTask(highlighted);highlighted=''}
  }
  function focusTask(id){const row=document.querySelector('[data-task-row="'+CSS.escape(id)+'"]');if(row){row.focus();row.scrollIntoView({block:'center'})}}
  function results(){
    const q=document.querySelector('#findInput').value.trim().toLowerCase();
    const matchesName=t=>t.name.toLowerCase().includes(q);
    const tasks=model.tasks.filter(matchesName),jobs=model.jobs.filter(j=>matchesName(task(j.task)));
    const item=(kind,id,title,detail)=>'<button class="result" data-result="'+kind+'" data-id="'+id+'"><strong>'+esc(title)+'</strong><small>'+esc(detail)+'</small>'+ic('arrow')+'</button>';
    $('#matches').innerHTML=(tasks.length?'<h3>录制任务</h3>'+tasks.map(t=>item('task',t.id,t.name,schedule(t))).join(''):'')+
      (jobs.length?'<h3>录音与文稿</h3>'+jobs.map(j=>item('job',j.id,task(j.task).name,statuses[j.state]+' · '+when(j.at))).join(''):'')||'<p class="empty">没有匹配的任务或录音</p>';
  }
  function find(){if(sheet.open)return;closeMenu();$('#findInput').value='';results();if(!finder.open)finder.showModal();$('#findInput').focus()}
  function closeMenu(focus=false){const m=document.querySelector('.channel-picker[open]');if(m){m.open=false;if(focus)m.querySelector('summary').focus()}}
  document.addEventListener('input',e=>{if(e.target.id==='findInput')results()});
  document.addEventListener('click',e=>{
    if(e.target.closest('[data-find]')){find();return}
    const result=e.target.closest('[data-result]');
    if(result){finder.close();if(result.dataset.result==='job')openModal('job',result.dataset.id);else if(page==='tasks')focusTask(result.dataset.id);else{highlighted=result.dataset.id;location.hash=route('tasks')}return}
    if(e.target.closest('[data-dismiss-finder]'))finder.close();
    if(e.target===finder){const r=finder.getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)finder.close()}
    if(!e.target.closest('.channel-picker')||e.target.closest('.quicklink'))closeMenu();
  });
  document.addEventListener('focusin',e=>{if(!e.target.closest('.channel-picker'))closeMenu()});
  document.addEventListener('keydown',e=>{
    if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'&&!sheet.open){e.preventDefault();find();return}
    if(e.key==='Escape'&&!finder.open&&!sheet.open)closeMenu(true);
    if(e.target.id==='findInput'&&(e.key==='ArrowDown'||e.key==='Enter')){const first=$('#matches .result');if(first){e.preventDefault();if(e.key==='Enter')first.click();else first.focus()}}
  });
  document.addEventListener('pointerover',e=>{
    const target=e.target.closest('.p1 .channel,.p1 .channel-picker summary');
    if(!target)return;
    const nav=target.closest('.channels'),x=target.getBoundingClientRect(),base=nav.getBoundingClientRect();
    nav.style.setProperty('--light-w',x.width+'px');nav.style.setProperty('--light-x',(x.left-base.left)+'px');nav.style.setProperty('--lit','1');
  });
  document.addEventListener('pointerout',e=>{const nav=e.target.closest('.p1 .channels');if(nav&&!nav.contains(e.relatedTarget))nav.style.setProperty('--lit','0')});
  document.addEventListener('change',e=>{if(e.target.matches('.filter')&&page==='lib')location.hash=route('lib',e.target.value)});
  function taskSaved(id){if(page==='tasks')focusTask(id);else{highlighted=id;location.hash=route('tasks')}}
  return {enter,render,taskSaved};
})();

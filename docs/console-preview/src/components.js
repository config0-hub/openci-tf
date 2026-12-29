const $=s=>document.querySelector(s)
const esc=x=>String(x).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;').replaceAll('>','&gt;')
const ico=(name,size=16)=>`<svg width="${size}" height="${size}" aria-hidden="true"><use href="#i-${name}"/></svg>`
const logo=p=>`<span class="native ${p}">${ico(p,30)}</span><span class="product-name">${products[p]}<small>openci-${p}</small></span>`
const brand=p=>`<div class="brand">${mascots[p]}OpenCI</div>`
const rowIcon=r=>`<span class="type-icon ${r.drift?'dr':'pl'}">${ico(r.drift?'radar':'file-diff',19)}</span>`
const direction={Completed:'done',Failed:'bad','In progress':'busy',Unknown:'neutral',Clean:'ok',Drifted:'warn'}
function deletionLabel(n){
  return n+' '+byProduct('to destroy',n===1?'delete':'deletes',n===1?'removal':'removals')
}
const warningLabel=r=>r.risk?deletionLabel(r.totals[2]):r.expired?'Expired':''
// The registry is newest first. List sorting and filters must never redefine recency.
const latestDrift=r=>rows.find(t=>t.i===r.i&&t.drift)
const latestRun=r=>rows.find(t=>t.i===r.i)
const historicalCheck=r=>r.drift&&r!==latestDrift(r)
const runDate=r=>formatDay(r.time)+', '+clock(r.time).slice(0,5)+' UTC'
const findingLabel=r=>r.finding||warningLabel(r)
function finding(r){
  return r.drift?status(r.finding):`<span class="status warn"><span class="sig">${ico('triangle-alert',17)}</span>${warningLabel(r)}</span>`
}
function status(label){
  const kind=direction[label]
  const symbol={done:'circle-check',ok:'check',bad:'x',busy:'loader-circle',neutral:'circle-question-mark',warn:'triangle-alert'}[kind]
  return `<span class="status ${kind}"><span class="sig">${ico(symbol,kind==='ok'||kind==='bad'?12:17)}</span>${label}</span>`
}
const action=(cmd,icon,label,cls='btn')=>`<button type="button" class="${cls}" data-act="${cmd}" aria-label="${label}" title="${label}">${ico(icon,17)}<span>${label}</span></button>`
const copy=(val,label)=>`<button class="iconbtn copy" data-copy="${esc(val)}" aria-label="Copy ${label}" title="Copy ${label}">${ico('copy',14)}</button>`
const url=(id='',page=view,p=product)=>'#/'+p+'/'+page+(id?'/'+id:'')
const nav=(to,text,count)=>`<a href="${url('',to)}" ${to===view?'aria-current="page"':''}>${ico(to==='runs'?'circle-play':'radar',18)}${text}<span class="nav-count">${count}</span></a>`
function themeButton(){
  const light=document.documentElement.dataset.theme==='light'
  const label=light?'Switch to dark mode':'Switch to light mode'
  const button=$('[data-act=theme]')
  button.title=label
  button.setAttribute('aria-label',label)
  button.innerHTML=ico(light?'moon':'sun',18)
}
function mast(){
  const title=isDrift()?'Drift':'Runs'
  $('#mast').innerHTML=`<div class="mast">
    <div class="rail">
      ${brand(product)}
      ${PIN?`<div class="product">${logo(product)}</div>`:`<div class="switcher"><button class="product" aria-expanded="false" aria-controls="products" aria-label="Switch product, ${products[product]}" data-act="switch">${logo(product)}${ico('chevrons-up-down')}</button>
        <div class="fly products" id="products" hidden>${Object.keys(products).map(p=>`<a class="product" href="${url('',view,p)}" ${p===product?'aria-current="true"':''}>${logo(p)}${p===product?ico('check'):''}</a>`).join('')}</div></div>`}
      <nav aria-label="Primary"><h2>Activity</h2>
        ${nav('runs','Runs',rows.length)}${nav('drift','Drift',rows.filter(r=>r.drift&&r===latestDrift(r)).length)}
      </nav>
      <div class="resources"><h2>Help</h2>
        ${action('guide','book-open','PR guide','guide')}
        ${action('keys','keyboard','Keyboard shortcuts','keys')}
      </div>
    </div>
    <div class="tools">
      <div class="path">${current?`<a href="${url()}">${title}</a><span>/</span> ${current.target}`:title}</div>
      <button type="button" class="quiet sample" data-act="sample" aria-label="Sample data as of December 29, 2026 at 13:30 UTC" title="About this offline sample">
        ${ico('clock-3',15)}<span>Sample<span class="day"> · Dec 29, 2026</span> · 13:30 UTC</span>
      </button>
      <button type="button" class="iconbtn theme" data-act="theme"></button>
    </div></div>`
  themeButton()
}
const filters={
 runs:[['all','All runs',()=>true],['attention','Needs attention',r=>r.attention],['risk','Risky plans',r=>r.risk],['failed','Failed',r=>r.failed],['busy','In progress',r=>r.running]],
 drift:[['all','All targets',()=>true],...['Drifted','Unknown','Clean'].map(key=>[key.toLowerCase(),key,r=>r.finding===key])]
}
const more=()=> (isDrift()?[]:[['verb','Run type',['Plan','Drift']]]).concat([
 ['execution','Execution',['Completed','Failed',...(isDrift()?[]:['In progress'])]],
 ['env','Environment',['prod','staging','dev']],['region','Region',[...new Set(rows.map(r=>r.region))]],
 ['when','Started',['Last hour','Last 24 hours','Last 3 days']]])
const filterCount=()=>more().filter(([k])=>state[k]).length
const filtered=()=>!!(state.query||state.repo||filterCount()||state.group!=='all')
function select(field,label,options,first){
  return `<select aria-label="${label}" data-filter="${field}"><option value="">${first||'All'}</option>${options.map(v=>`<option ${state[field]===v?'selected':''}>${v}</option>`).join('')}</select>`
}
const mapMode=()=>!isDrift()&&state.layout==='map'
const orderOptions='<option value="time-desc">Newest first</option><option value="time-asc">Oldest first</option><option value="target-asc">Target A–Z</option><option value="target-desc">Target Z–A</option>'
function list(){
  const drift=isDrift()
  $('#content').innerHTML=`<div class="frame list">
   <div class="titlebar">
    <div class="heading"><h1>${drift?'Drift':'Runs'}</h1>${drift?'<span class="subhead">Latest check per target</span>':''}</div>
    ${drift?'':`<div class="layout" role="group" aria-label="Runs view">
      ${['list','map'].map(key=>`<button data-layout="${key}" aria-pressed="${state.layout===key}">${ico(key,17)}${key==='list'?'List':'Map'}</button>`).join('')}
    </div>`}
   </div>
   <div class="toolbar">
    <div class="quick-nav">
      <button class="shift before" aria-controls="tabs" aria-label="Show earlier filters" data-shift="-1" hidden>${ico('chevron-left',19)}</button>
      <div id="tabs" class="tabs ${view}" role="group" aria-label="Quick filters"></div>
      <button class="shift after" aria-controls="tabs" aria-label="Show more filters" data-shift="1" hidden>${ico('chevron-right',19)}</button>
    </div>
    <div class="controls">
     <div class="search">${ico('search',16)}<input type="search" aria-label="Search ${view}" id="search" autocomplete="off" spellcheck="false" placeholder="Search target, PR, commit or run ID" value="${esc(state.query)}"><kbd>/</kbd></div>
     <label class="btn repo">${ico('github',16)}${select('repo','Repository',[...new Set(rows.map(r=>r.repo))].sort(),'All repositories')}${ico('chevron-down',14)}</label>
     <button class="btn filter" data-act="filters" aria-expanded="${state.filtersOpen}" aria-controls="filters">${ico('list-filter',17)}Filters<span id="fcount"></span></button>
     ${mapMode()?`<select id="maporder" data-order aria-label="Sort runs" title="Group each page by repository in order of first match">${orderOptions}</select>`:''}
     <span id="count" role="status"></span>
    </div>
   </div>
   <div class="filters" id="filters" ${state.filtersOpen?'':'hidden'}><label class="mobileorder">Sort by<select aria-label="Sort runs" data-order id="ordering">${orderOptions}</select></label>${more().map(([key,label,opts])=>`<label>${label}${select(key,label,opts)}</label>`).join('')}<button class="link" data-act="resetMore">Reset filters</button></div>
   <div id="active"></div><div id="results"></div>
  </div>`
  $('#tabs').addEventListener('scroll',filterEdges,{passive:true})
  results()
}
// Keep a focused shortcut and its count clear of either scroll control.
function filterEdges(){
  const rail=$('#tabs')
  if(!rail)return
  const before=$('.shift.before'),after=$('.shift.after')
  before.hidden=rail.scrollLeft<=1
  after.hidden=rail.scrollWidth-rail.clientWidth-rail.scrollLeft<=1
  // Name the active filter beside Clear all while its button is obscured.
  const chip=$('[data-act="clearGroup"]')
  if(!chip)return
  const active=$('#tabs [aria-pressed=true]')
  const left=active.offsetLeft-rail.scrollLeft
  const inset=control=>control.hidden?0:control.offsetWidth+8
  chip.hidden=left>=inset(before)&&left+active.offsetWidth<=rail.clientWidth-inset(after)
}
function showFilter(button){
  if(!button)return
  const rail=$('#tabs')
  filterEdges()
  const left=button.offsetLeft-rail.scrollLeft
  const right=left+button.offsetWidth
  if(left<$('.shift.before').offsetWidth+4)rail.scrollLeft+=left-48
  else if(right>rail.clientWidth-$('.shift.after').offsetWidth-4)rail.scrollLeft+=right-rail.clientWidth+48
  filterEdges()
}
function revealActive(){
  showFilter($('#tabs :focus')||$('#tabs [aria-pressed=true]'))
}
function scopeRows(){
  const base=isDrift()?rows.filter(r=>r.drift&&r===latestDrift(r)):rows
  const terms=state.query.trim().toLowerCase().split(/\s+/)
  return base.filter(r=>{
    if(['repo','env','region','execution','verb'].some(k=>state[k]&&r[k]!==state[k]))return false
    if(state.when&&snapshot-r.time>({'Last hour':1,'Last 24 hours':24,'Last 3 days':72}[state.when]*36e5))return false
    const text=[r.id,r.sha,r.repo,r.actor,'#'+r.pr,r.title,r.folder,r.slug,r.target,r.region,r.account,r.verb,r.execution,r.finding,r.command,r.risk?'risky':'',r.expired?'expired':'',product==='cf'?r.arn:''].join(' ').toLowerCase()
    return terms.every(q=>text.includes(q))
  })
}
const quickTitles={attention:'Failed runs, risky or expired plans, detected or unknown drift',risk:'Plans with destructive changes',unknown:'No conclusive drift evidence',clean:'A successful check explicitly reported no differences'}
function results(){
  document.querySelectorAll('[data-order]').forEach(el=>el.value=state.sort+(state.asc?'-asc':'-desc'))
  const base=scopeRows(), options=filters[view], drift=isDrift()
  const focus=document.activeElement?.dataset
  $('#tabs').innerHTML=options.map(([key,name,pred])=>`<button data-group="${key}" aria-pressed="${state.group===key}" title="${quickTitles[key]||name}">${key==='all'?'':'<i aria-hidden="true"></i>'}${name}<span>${base.filter(pred).length}</span></button>`).join('')
  $('#fcount').textContent=filterCount()||''
  const [,groupName,matches]=options.find(o=>o[0]===state.group)
  const groupChip=state.group==='all'?'':`<button class="filtertag" data-act="clearGroup" aria-label="Remove ${groupName} filter" hidden>${groupName} ${ico('x',13)}</button>`
  $('#active').innerHTML=groupChip+more().filter(([k])=>state[k]).map(([k,label])=>`<button class="filtertag" data-unset="${k}">${label} · ${state[k]} ${ico('x',13)}</button>`).join('')+(filtered()?'<button class="link" data-act="clear">Clear all</button>':'')
  const filteredRows=base.filter(matches).sort((a,b)=>(state.asc?1:-1)*(state.sort==='time'?a.time-b.time:a.target.localeCompare(b.target)))
  const count=filteredRows.length
  state.page=Math.max(0,Math.min(state.page,Math.ceil(count/limit)-1))
  const start=state.page*limit, page=filteredRows.slice(start,start+limit)
  const th=(label,k)=>`<th scope="col" aria-sort="${state.sort===k?(state.asc?'ascending':'descending'):'none'}"><button data-sort="${k}">${label}${ico(state.sort===k?state.asc?'arrow-up':'arrow-down':'arrow-up-down',14)}</button></th>`
  const targetCol=th('Target','target')
  const chronology=`<th class="checks-head" scope="col"><span class="sr check-label">Recent checks</span><span class="sequence">Older ${ico('arrow-right',14)} <strong>Latest</strong></span></th>`
  const headers=drift?targetCol+'<th>Drift status</th><th>Execution</th>'+chronology:'<th>Run</th>'+targetCol+'<th>Result</th><th>Execution</th>'
  const controls=count>limit?`<div class="pages"><button class="iconbtn" aria-label="Previous page" data-page="-1" ${!start?'disabled':''}>${ico('chevron-left')}</button>${Array.from({length:Math.ceil(count/limit)},(_,n)=>`<button class="iconbtn" data-goto="${n}" aria-label="Page ${n+1}" ${n===state.page?'aria-current="page"':''}>${n+1}</button>`).join('')}<button class="iconbtn" aria-label="Next page" data-page="1" ${start+limit>=count?'disabled':''}>${ico('chevron-right')}</button></div>`:''
  const unit=drift?'target':'run'
  const content=mapMode()?runMap(page):`<table class="${view}" aria-label="${drift?'Latest drift checks':'Run history'}"><thead><tr>${headers}<th>Pull request</th>${th(drift?'Checked':'Started','time')}<th aria-label="Details"></th></tr></thead><tbody>${page.map(row).join('')}</tbody></table>`
  disconnectMap()
  $('#results').innerHTML=count?`<div class="${mapMode()?'map-results':'panel registry'}">${content}
   <div class="foot"><span>${start+1}–${start+page.length} of ${count} ${unit}${count!==1?'s':''}</span>${controls}<span class="stamp">${ico('clock-3',14)} Dec 29, 2026 · 13:30 UTC</span></div></div>`:`<div class="panel empty">${ico('search',28)}<h2>No matching ${unit}s</h2><p>Try a different search or remove a filter.</p><button data-act="clear" class="btn primary">Clear search and filters</button></div>`
  if(mapMode()&&count)connectMap()
  revealActive()
  $('#count').textContent=(count>limit?`${start+1}–${start+page.length} of `:'')+count+' '+unit+(count===1?'':'s')
  for(const k of ['group','sort','goto','page'])if(focus?.[k])document.querySelector(`[data-${k}="${focus[k]}"]:not(:disabled)`)?.focus({preventScroll:true})
}
function result(r){
  if(historicalCheck(r))return `<span class="past-result">${status(r.finding)}<small>Historical</small></span>`
  if(r.drift)return status(r.finding)
  if(r.failed)return `<span class="bad">${byProduct('Validation error','Preview failed','Invalid template')}</span>`
  if(r.running)return '<span class="muted">Planning…</span>'
  if(!r.ops.length)return '<span class="muted">No changes</span>'
  const warning=warningLabel(r)
  const counts=r.totals.map((n,i)=>`<span class="op o${i} ${n?'':'zero'}" title="${operationNames[product][i]} ${n}" aria-label="${operationNames[product][i]} ${n}">${['+','~','−'][i]}${n}</span>`).join('')
  return `<div class="numbers">${counts}${warning?`<span class="risk">${ico('triangle-alert',15)}${warning}</span>`:''}</div>`
}
function historyStrip(r){
  return `<div class="strip" role="group" aria-label="Checks, oldest to newest">${rows.filter(t=>t.drift&&r.i===t.i).reverse().map(t=>{
    const label=`${t===r?'Latest drift check':'Historical check'} · ${runDate(t)} · ${t.finding} · ${t.execution}`
    return `<a href="${url(t.short)}" data-check="${t.short}" ${t===r?'aria-current="true"':''} class="${direction[t.finding]}" title="${label}" aria-label="${label}">${ico(t.finding==='Clean'?'check':t.finding==='Drifted'?'triangle-alert':'circle-question-mark',14)}</a>`
  }).join('')}</div>`
}
function runLink(r,label){
  return `<a class="open" href="${url(r.short)}" data-id="${r.short}" aria-label="${historicalCheck(r)?'Historical check':r.verb} · ${r.target} · ${findingLabel(r)?findingLabel(r)+" · ":""}${r.execution} · PR ${r.pr}">${label}</a>`
}
function row(r){
  const drift=isDrift()
  const anchor=label=>runLink(r,label)
  const target=`<td class="target"><strong>${drift?anchor(r.target):r.target}</strong><small>${r.repo}</small></td>`
  const run=`<td class="run"><div>${rowIcon(r)}<div>${anchor(r.verb)}<small class="mono">${r.short}</small></div></div></td>`
  const exec=`<td class="exec">${status(r.execution)}</td>`
  return `<tr data-key="${r.short}">
    ${drift?target+`<td class="out">${status(r.finding)}</td>`+exec+`<td class="trend">${historyStrip(r)}</td>`:run+target+`<td class="out">${result(r)}</td>`+exec}
    <td class="source"><div>${ico('git-pull-request',15)}<span>#${r.pr}</span><span class="truncate" title="${esc(r.title)}">${r.title}</span></div><small>${ico('git-commit-horizontal',15)}<span class="mono">${r.sha.slice(0,7)}</span> · ${r.actor}</small></td>
    <td class="time" title="${formatDay(r.time)}, ${clock(r.time)} UTC">${ago(r.time)}<small>${ico('timer',13)}${duration(r.seconds)}${r.running?'+':''}</small></td>
    <td class="go">${ico('chevron-right',17)}</td></tr>`
}

let product,view,rows,state,current,toastTimer
const limit=10, states={}
const isDrift=()=>view==='drift'
const byProduct=(tf,pulumi,cf)=>({tf,pulumi,cf})[product]
const initial=()=>({layout:'map',collapsed:new Set(),expanded:new Set(),query:'',repo:'',page:0,group:'all',sort:'time',asc:false,scroll:0,last:'',lastCheck:'',filtersOpen:false})
const dialog=$('dialog')
const preview=$('#preview'), scrollRoot=preview||document.scrollingElement
function revealRow(link){
  const bounds=link.closest('[data-key]').getBoundingClientRect()
  const top=preview?.getBoundingClientRect().top||0
  const bottom=top+scrollRoot.clientHeight
  const visibleTop=Math.max(top,$('#mast').getBoundingClientRect().bottom)
  if(bounds.top<visibleTop+8)scrollRoot.scrollTop+=Math.floor(bounds.top-visibleTop-8)
  else if(bounds.bottom>bottom-8)scrollRoot.scrollTop+=Math.ceil(bounds.bottom-bottom+8)
}
function route(initialLoad=false){
  const [_,p,v,id]=location.hash.split('/')
  product=PIN||(Object.hasOwn(products,p)?p:'tf')
  view=v==='drift'?'drift':'runs'
  document.documentElement.dataset.product=product
  state=states[product+view]??=initial()
  rows=records(product)
  // The route keeps the originating list, even when history opens another run type.
  current=rows.find(r=>r.short===id)
  document.title=`${current?current.verb+' · '+current.target:isDrift()?'Drift':'Runs'} — OpenCI ${products[product]}`
  if(dialog.open)dialog.close()
  disconnectMap()
  mast()
  if(current)detail(current)
  else list()
  const remembered=!current&&state.last&&(
    (state.lastCheck&&$(`[data-check="${state.lastCheck}"]`))||$(`[data-id="${state.last}"]:not([hidden] *)`)
  )
  scrollRoot.scrollTop=current?0:state.scroll
  if(!initialLoad)(remembered||$('#content')).focus({preventScroll:true})
  if(remembered)revealRow(remembered)
}
function hideSwitch(restore=false){
  if(!$('.products')||$('.products').hidden)return
  $('.products').hidden=true
  $('[data-act="switch"]').setAttribute('aria-expanded','false')
  if(restore)$('[data-act="switch"]').focus()
}
function update(patch={},page=0,paging=false){
  state.collapsed.clear()
  Object.assign(state,patch,{page})
  results()
  if(paging){$('#results').scrollIntoView({block:'start'});$('.open')?.focus({preventScroll:true})}
}
function clearAll(){
  for(const [k] of more())delete state[k]
  Object.assign(state,initial(),{layout:state.layout})
  list()
  $('#search').focus()
}
function notify(text){
  $('#toast').textContent=text
  clearTimeout(toastTimer)
  toastTimer=setTimeout(()=>$('#toast').textContent='',2000)
}
async function copyValue(value,button){
  try{
    await navigator.clipboard.writeText(value)
    if(!button.classList.contains('copy')){notify('Review summary copied');return}
    const before=button.innerHTML
    button.innerHTML=ico('check',15)
    setTimeout(()=>button.innerHTML=before,1400)
    notify('Copied to clipboard')
  }catch{
    dialog.innerHTML=`<div class="sectionhead"><h2 id="dialogTitle">Copy selected text</h2>${action('close','x','Close','iconbtn')}</div><div class="help"><p>Clipboard access is unavailable. Use your device’s copy command.</p><textarea readonly aria-label="Text to copy">${esc(value)}</textarea></div>`
    dialog.showModal()
    $('textarea').select()
  }
}
document.addEventListener('input',e=>{
  if(e.target.id==='search')update({query:e.target.value})
})
document.addEventListener('change',e=>{
  if(e.target.hasAttribute('data-order')){
    const [sort,order]=e.target.value.split('-')
    update({sort,asc:order==='asc'})
  }
  const key=e.target.dataset.filter
  if(key)update({[key]:e.target.value})
})
document.addEventListener('click',e=>{
  const a=e.target.closest('a')
  if(!e.target.closest('.switcher')||a)hideSwitch()
  if(e.target===dialog&&e.target.closest('dialog')){ const b=dialog.getBoundingClientRect();if(e.clientX<b.left||e.clientX>b.right||e.clientY<b.top||e.clientY>b.bottom)dialog.close();return }
  if(a?.classList.contains('skip')){e.preventDefault();$('#content').focus();return}
  const tr=e.target.closest('[data-key]')
  if(!current&&a){
    state.scroll=scrollRoot.scrollTop
    if(tr){
      state.last=tr.dataset.key
      state.lastCheck=a?.dataset.check||''
    }
  }
  // A srcdoc frame inherits the host's base URL. Keep navigation inside the demo.
  if(preview&&a?.getAttribute('href')?.startsWith('#/')){
    e.preventDefault()
    location.hash=a.getAttribute('href')
    return
  }
  if(tr&&!a&&!e.target.closest('button,.info')&&!window.getSelection().toString()){tr.querySelector('.open').click();return}
  const b=e.target.closest('button')
  if(!b)return
  const d=b.dataset
  if(d.act==='theme'){
    const root=document.documentElement
    root.dataset.theme=root.dataset.theme==='dark'?'light':'dark'
    themeButton()
    revealActive()
    drawMap()
  }
  if(d.layout&&state.layout!==d.layout){
    state.layout=d.layout
    state.collapsed.clear()
    list()
    $('[data-layout="'+d.layout+'"]').focus({preventScroll:true})
  }
  if(d.repository||d.info)toggleNode(b)
  if(d.copy)copyValue(d.copy,b)
  if(d.shift){
    const rail=$('#tabs')
    const forward=d.shift==='1'
    const options=[...rail.children]
    const next=forward?options.find(o=>o.offsetLeft+o.offsetWidth>rail.scrollLeft+rail.clientWidth-b.offsetWidth):
      options.reverse().find(o=>o.offsetLeft<rail.scrollLeft+b.offsetWidth)
    rail.scrollLeft=forward?rail.scrollWidth:0
    next?.focus({preventScroll:true})
    filterEdges()
  }
  if(d.group)update({group:d.group})
  if(d.sort)update({sort:d.sort,asc:state.sort===d.sort?!state.asc:d.sort==='target'})
  if(d.page||d.goto)update({},d.page?state.page+Number(d.page):Number(d.goto),true)
  if(d.unset){update({[d.unset]:''});$('select[data-filter="'+d.unset+'"]').value='';$('.filter').focus()}
  if(d.act==='switch'){
    const menu=$('.products')
    menu.hidden=!menu.hidden
    b.setAttribute('aria-expanded',String(!menu.hidden))
    if(!menu.hidden)menu.querySelector('[aria-current]')?.focus()
  }
  if(d.act==='filters'){
    const panel=$('.filters')
    state.filtersOpen=panel.hidden
    panel.hidden=!state.filtersOpen
    b.setAttribute('aria-expanded',String(state.filtersOpen))
  }
  if(d.act==='resetMore'){
    state.sort='time';state.asc=false
    for(const [key] of more()){state[key]='';$('select[data-filter="'+key+'"]').value=''}
    update()
  }
  if(d.act==='clearGroup'){
    update({group:'all'})
    $('[data-group="all"]').focus({preventScroll:true})
  }
  if(d.act==='clear')clearAll()
  if(d.act==='close')dialog.close()
  if(['sample','keys','guide'].includes(d.act))openHelp(d.act)
  if(d.pane)showPane(d.pane)
})
document.addEventListener('focusin',e=>{
  if(!e.target.closest('.switcher'))hideSwitch()
  if(e.target.matches('[data-group]'))showFilter(e.target)
  if(e.target.matches('tbody a:focus-visible,.leaf .open:focus-visible'))revealRow(e.target)
})
window.addEventListener('resize',revealActive)
document.fonts.ready.then(revealActive)
document.addEventListener('keydown',e=>{
  if(e.ctrlKey||e.metaKey||e.altKey||dialog.open)return
  const key=e.key
  if(e.target.matches('[data-group]')&&['ArrowRight','ArrowLeft','Home','End'].includes(key)){
    e.preventDefault()
    const options=[...$('#tabs').children]
    const i=options.indexOf(e.target)
    const n={Home:0,End:options.length-1,ArrowRight:i+1,ArrowLeft:i-1}[key]
    options[n]?.focus({preventScroll:true})
    return
  }
  if(key==='Escape'){
    if($('.products')&&!$('.products').hidden){hideSwitch(true);return}
    if(e.target.id==='search'&&state.query){e.preventDefault();e.target.value='';update({query:''});return}
    if(current){location.hash=url();return}
    if(!$('.filters').hidden){$('.filter').click();$('.filter').focus();return}
    e.target.blur();return
  }
  if(e.target.matches('input,select,textarea'))return
  if(key==='?'){e.preventDefault();openHelp('keys');return}
  if(key==='/'&&!current){e.preventDefault();$('#search').focus();$('#search').select();return}
  if(key==='ArrowDown'||key==='ArrowUp'){
    const menu=$('.products')&&!$('.products').hidden
    const links=[...document.querySelectorAll(menu?'.products a':'.open:not([hidden] *)')]
    if(!links.length||(!menu&&!e.target.matches('.open,body,main')))return
    e.preventDefault()
    const i=links.indexOf(e.target)
    links[i<0?0:(i+(key==='ArrowDown'?1:-1)+links.length)%links.length].focus({preventScroll:!menu})
  }
})
history.scrollRestoration='manual'
window.addEventListener('hashchange',()=>route())
route(true)

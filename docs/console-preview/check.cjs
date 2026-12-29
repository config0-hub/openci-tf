const {chromium}=require(process.env.PLAYWRIGHT_PATH||'playwright')
const {pathToFileURL}=require('node:url')
const assert=require('node:assert/strict')
const {mkdirSync,readFileSync,writeFileSync}=require('node:fs')
const {createHash}=require('node:crypto')
process.chdir(__dirname)
const captureDir='captures'
const digest=file=>createHash('sha256').update(readFileSync(file)).digest('hex')
const animals={tf:'owl',pulumi:'hummingbird',cf:'fox'}
const productNames={tf:'Terraform',pulumi:'Pulumi',cf:'CloudFormation'}
const desktop={width:1280,height:900}, mobile={width:390,height:844}
async function run(){
 const browser=await chromium.launch({headless:true,chromiumSandbox:true,executablePath:'/usr/bin/google-chrome',args:['--disable-background-networking','--disable-component-update','--no-first-run']})
 try{
 const ctx=await browser.newContext({offline:true,serviceWorkers:'block',viewport:desktop,deviceScaleFactor:1,hasTouch:true,reducedMotion:'reduce'})
 const blocked=[],errors=[]
 await ctx.route('**/*',req=>{const u=req.request().url();if(u.startsWith(pathToFileURL(__dirname+'/').href))return req.continue();blocked.push(u);return req.abort()})
 await ctx.addInitScript(()=>Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async value=>{window.testCopy=value}}}))
 const p=await ctx.newPage()
 p.setDefaultTimeout(3000)
 p.on('pageerror',e=>{errors.push(e.message);console.error('pageerror',e)})
 p.on('console',m=>{if(m.type()==='error')errors.push(m.text())})
 const load=async(file='index')=>{await p.goto(pathToFileURL(__dirname+'/'+file+'.html').href);await p.evaluate(()=>document.fonts.ready);await p.waitForSelector('.open')}
 const click=s=>p.locator(s).first().click()
 const showList=async()=>{await click('[data-layout=list]');await p.waitForSelector('table.runs')}
 const nav=async s=>{await click(s);await p.waitForSelector('table')}
 const files=['index','openci-tf','openci-pulumi','openci-cf','inline'].map(f=>f+'.html')
 const builds=Object.fromEntries(files.map(file=>[file,digest(file)]))
 const captures={}
 const snap=async (name,fullPage=false)=>{
   await p.mouse.move(1,1)
   await p.evaluate(()=>document.fonts.ready)
   const info=await p.evaluate(()=>[document.title,document.documentElement.scrollWidth,document.documentElement.scrollHeight,Array.from(document.querySelectorAll('table th,table td,.facts>div,.next,.banner,.record dd,.tree,.repo-node,.leaf,.leaf-line,.leaf .out,.mast,.panes')).filter(x=>x.offsetWidth>0&&x.scrollWidth>x.clientWidth+2).map(x=>[x.className||x.tagName,x.scrollWidth-x.clientWidth])])
   console.log(name,JSON.stringify(info))
   assert.equal(info[1],p.viewportSize().width,name+' page width')
   assert.deepEqual(info[3],[],name+' clipped controls')
   const file=name+'.png', path=captureDir+'/'+file
   const url=new URL(p.url())
   const source=url.pathname.split('/').pop()
   assert(builds[source])
   const state=await p.evaluate(()=>({theme:document.documentElement.dataset.theme,layout:document.querySelector('[data-layout][aria-pressed=true]')?.dataset.layout}))
   await p.screenshot({path,fullPage,animations:'disabled'})
   captures[file]={source,view:url.hash,...state,...p.viewportSize(),...(fullPage?{height:info[2]}:{}),sha256:digest(path)}
 }
 const open=async(idx=0)=>{await p.locator('.open').nth(idx).click();await p.waitForSelector('#pane')}
 if(process.argv.includes('--map')){
   await mapChecks(p,load,click)
   assert.deepEqual(errors,[]);assert.deepEqual(blocked,[])
   return
 }
 if(process.argv.includes('--verify-layouts')){
   await load();await click('nav a[href*=drift]');await p.waitForSelector('.trend')
   await roundFour(p,load,click,async()=>{})
   await load();await showList()
   await roundThree(p,load,click,async()=>{})
   assert.deepEqual(errors,[]);assert.deepEqual(blocked,[])
   return
 }
 if(process.argv.includes('--round2')){
   await roundTwo(p,load,click)
   assert.deepEqual(errors,[]);assert.deepEqual(blocked,[])
   console.log('PASS, no external requests or console errors')
   return
 }
 if(process.argv.includes("--only-test")){await exercise(p,load,open,click);assert.deepEqual(errors,[]);assert.deepEqual(blocked,[]);return}
 mkdirSync(captureDir,{recursive:true})
 await brandChecks(p,load,click,captures)
 for(const pr of ['tf','pulumi','cf']){
   await load('openci-'+pr)
   assert.equal(await p.getAttribute('.brand svg','data-animal'),animals[pr])
   await snap(pr+'-runs')
   await snap(productNames[pr].toLowerCase(),true)
   if(pr!=='tf'){
     await click('[data-act=theme]');await snap(pr+'-light')
     await click('[data-act=theme]')
   }
   if(pr==='tf'){
     await snap('tf-map-full',true)
     await click('[data-info]')
     await snap('expanded')
     await click('[data-info]')
     await showList()
     await snap('tf-list',true)
     await click('[data-act=theme]');await snap('light',true)
     await click('[data-layout=map]');await snap('light-map')
     await click('[data-act=theme]')
   }
   await open();await snap(pr+'-detail')
   if(pr==='cf'){
     await click('[data-act=guide]');await snap('cf-guide');await click('[data-act=close]')
   }
   await click('nav a[href*=drift]');await p.waitForSelector('.trend')
   await snap(pr+'-drift',true)
 }
 await load();await snap('demo')
 await click('nav a[href*=drift]');await p.waitForSelector('.trend')
 await click('[data-act=switch]');await nav('a[href="#/pulumi/drift"]');await p.waitForSelector('html[data-product=pulumi] .trend')
 await roundFour(p,load,click,snap)
 await p.setViewportSize(mobile);await load();await snap('mobile')
 await showList();await snap('mobile-list')
 await roundThree(p,load,click,snap)
 console.log('Captured',browser.version(),errors,blocked)
 if(process.argv.includes('--test')){await mapChecks(p,load,click);await roundTwo(p,load,click);await exercise(p,load,open,click)}
 assert.deepEqual(errors,[]);assert.deepEqual(blocked,[])
 for(const file of files)assert.equal(digest(file),builds[file])
 writeFileSync(captureDir+'/manifest.json',JSON.stringify({builds,captures},null,2)+'\n')
 console.log('PASS, no external requests or console errors')
 } finally {await browser.close()}
}
run().catch(e=>{console.error(e);process.exitCode=1})
async function exercise(p,load,open,click){
 const text=s=>p.locator(s).first().innerText()
 const count=s=>p.locator(s).count()
 const key=k=>p.keyboard.press(k)
 const verdict=async (finding,execution='Completed')=>{
   for(const pane of ['evidence','record','history']){
     await click('[data-pane='+pane+']')
     assert.deepEqual(await p.locator('.detailtitle .status').allTextContents(),[finding,execution])
     const box=await p.locator('.verdict').boundingBox()
     assert(box.y>=0&&box.y+box.height<p.viewportSize().height)
     assert.equal(await count('.verdict .done'),execution==='Completed'?1:0)
   }
   await click('[data-pane=evidence]')
 }
 const visibleCount=async name=>{
   const visible=await p.locator('[data-group='+name+'] span').evaluate(el=>{
     const rect=el.getBoundingClientRect(),rail=document.querySelector('#tabs').getBoundingClientRect()
     const inset=selector=>document.querySelector(selector).offsetWidth?54:0
     return rect.width>0&&rect.left>=rail.left+inset('.before')&&rect.right<=rail.right-inset('.after')
   })
   assert(visible,name+' filter count hidden')
 }
 const shown=s=>p.waitForSelector(s)
 const width=async(label='')=>{
   const info=await p.evaluate(()=>({vw:innerWidth,doc:document.documentElement.scrollWidth,overflow:[...document.querySelectorAll('td, .record dd, .facts > div, .summary, .detailgrid, .timeline, aside, .history,.help, .evidence, .titlebar,.mast, .filters, .list, .frame.detail, .operations, .detailtitle')].filter(el=>el.scrollWidth>el.clientWidth+2&&el.clientWidth).map(el=>[el.className,el.scrollWidth-el.clientWidth,el.textContent.slice(0,24)])}))
   if(info.vw<info.doc||info.overflow.length)console.log('width',label,JSON.stringify(info))
   assert.equal(info.vw,info.doc)
   assert.deepEqual(info.overflow,[],label)
 }
 await p.setViewportSize(desktop);await load();await click('[data-layout=list]')
 assert.equal(await p.evaluate(()=>navigator.onLine),false)
 assert.equal(await p.evaluate(()=>[...document.fonts].filter(f=>f.status==='loaded').length),2)
 assert.equal(await count('tbody tr'),10)
 assert((await p.locator('tbody tr').last().boundingBox()).y+63<desktop.height)
 assert.equal(await text('th:nth-child(3)'),'Result')
 assert.equal(await text('th:nth-child(4)'),'Execution')
 await key('/');assert.equal(await p.evaluate(()=>document.activeElement.id),'search')
 await p.keyboard.type('no-such-repository');await shown('.empty')
 await key('Escape');await shown('.open')
 await p.locator('#search').fill('payments #482')
 assert.equal(await count('tbody tr'),2)
 await click('[data-group=risk]');assert.equal(await count('tbody tr'),1)
 await click('[data-act=filters]');await p.selectOption('select[data-filter=region]','us-east-1')
 await p.selectOption('select[data-filter=repo]','acme/payments-infra')
 await open()
 assert.match(await text('.banner'),/destroy/)
 await click('details:nth-of-type(2) summary');assert.match(await text('.operations'),/visibility_timeout/)
 await click('[data-pane=record]');assert.match(await text('#pane'),/tfstate/)
 const sha=await p.locator('.record code').nth(1).textContent();assert.equal(sha.length,40)
 await click('[data-pane=history]');assert.ok(await count('.history a')>2)
 await key('Escape');await shown('.open')
 assert.equal(await p.locator('#search').inputValue(),'payments #482');assert.equal(await count('.open'),1)
 await click('[data-act=clear]');await p.locator('#search').fill(sha);assert.equal(await count('.open'),2)
 await click('[data-act=clear]');await click('[data-sort=target]');assert.match(await text('.target'),/billing/)
 await click('[data-goto="1"]');assert.equal(await text('.foot>span'),'11–20 of 51 runs')
 await open();await p.goBack();await shown('.open');assert.equal(await text('.foot>span'),'11–20 of 51 runs')
 await p.locator('.open').first().focus();await key('ArrowDown');await key('Enter');await shown('.review')
 await key('?');await shown('dialog[open]');await key('Escape');await p.waitForSelector('dialog',{state:'hidden'})
 await click('#back');await shown('.open')
 await click('[data-act=sample]');await shown('dialog[open]');await click('[data-act=close]')
 await click('[data-act=switch]');await key('ArrowDown');await key('Enter');await shown('html[data-product=pulumi] .open')
 for(const pr of ['tf','pulumi','cf']){
   await load('openci-'+pr);await click('[data-layout=list]')
   assert.equal(await count('[data-act=switch]'),0)
   assert.equal(await p.locator('html').getAttribute('data-product'),pr)
   assert.equal(await count('td.exec .ok'),0)
   assert.equal(await text('.exec'),'Completed')
   if(pr==='cf'){
     const color=sel=>p.locator(sel).first().evaluate(el=>getComputedStyle(el).color)
     assert.equal(await color('.source div span'),await color('.target strong'))
     assert.equal(await color('tbody .pl'),await color('.source div svg'))
     assert.notEqual(await color('tbody .pl'),await color('.bad'))
   }
   await click('[data-group=risk]');assert.equal(await count('.open'),2)
   await open();await shown('.operations')
   await verdict({tf:'1 to destroy',pulumi:'1 delete',cf:'1 removal'}[pr])
   assert.match(await text('.banner'),/destroyed|delete|removal/)
   await click('.next [data-copy]')
   assert((await p.evaluate(()=>window.testCopy)).includes('OpenCI · offline sample'))
   await click('[data-act=guide]');await shown('dialog[open]')
   const guide=await text('dialog')
   assert(guide.includes(pr+' apply confirm <token>'))
   assert(guide.includes(pr==='tf'?'tf drift pipeline payments-prod':pr+' drift infra/payments/prod'))
   await click('dialog summary');assert((await text('dialog')).includes(pr+' destroy confirm <token>'))
   await key('Escape')
   await click('[data-pane=record]');const id=await text('.record code');assert.equal(id.length,pr==='tf'?22:64)
   await click('#back');await shown('.open')
   await p.locator('#search').fill(id);assert.equal(await count('.open'),1)
   await click('[data-act=clear]');await click('[data-group=busy]');await open()
   assert.equal(await count('.operations'),0)
   await click('nav a[href*=drift]');await shown('.trend')
   assert.equal(await count('.open'),10)
   await click('[data-group=unknown]');assert.equal(await count('.open'),2)
   assert(!(await text('tbody')).includes('Clean'))
   if(pr==='tf')assert((await text('tbody')).includes('Completed'))
   await open();assert.match(await text('.banner'),/unknown/)
   await verdict('Unknown','Failed')
   await click('#back');await shown('.open')
   await click('[data-group=drifted]');await open();await verdict('Drifted')
   if(pr==='cf'){assert.equal(await count('.operations'),0);assert((await text('.evidence')).includes('DRIFTED'));assert(!(await text('.evidence')).includes('EdgeCache'))}
   if(pr==='pulumi'){assert.match(await text('.operations'),/aws:route53/);assert.match(await text('.next'),/Earlier tokens/)}
   await click('#back');await shown('.open');await click('[data-group=clean]');await open()
   assert.match(await text('.banner'),/No drift/);await verdict('Clean')
   await click('#back');await shown('.open');await click('.strip a');await shown('#pane');assert.match(await text('.detailtitle'),/Drift check/)
   console.log(pr,'pinned flows OK')
 }
 for(const w of [320,390,600,768,820,940,1024,1180,1280,1440]){
   await p.setViewportSize({width:w,height:900})
   await load()
   await width('tf map');await click('[data-layout=list]');await width('tf list')
   await click('[data-act=filters]');await width('tf filters')
   await click('[data-act=switch]');await click('a[href="#/cf/runs"]');await shown('html[data-product=cf] .open')
   await width('cf map');await click('[data-layout=list]');await width('cf list')
   await open();await width('cf detail')
   await click('[data-pane=record]');await width('cf record')
   await click('[data-pane=history]');await width('cf history')
   await click('nav a[href*=drift]');await shown('.trend');await width('cf drift')
 }
 await p.setViewportSize(mobile);await load();await p.tap('[data-layout=list]')
 await p.tap('[data-act=filters]');await p.selectOption('#ordering','target-asc');assert.match(await text('.target'),/billing/)
 await p.selectOption('#ordering','time-desc');await p.tap('[data-act=filters]')
 await p.tap('[data-group=risk]');await p.locator('tbody .target').first().tap();await shown('.banner')
 await p.tap('[data-pane=record]');await shown('.record')
 await p.tap('#back');await shown('.open');assert.equal(await count('.open'),2)
 await p.tap('[data-act=clear]')
 for(const name of ['all','attention','risk'])await visibleCount(name)
 await p.tap('.shift.after')
 await visibleCount('failed');await visibleCount('busy')
 await p.tap('[data-group=failed]')
 assert.equal(await count('.open'),4)
 await p.tap('.shift.before')
 await p.locator('[data-group=all]').focus()
 await key('End');await visibleCount('busy');await key('Enter')
 assert.equal(await count('.open'),1)
 await key('ArrowLeft');await visibleCount('failed');await key('Space')
 assert.equal(await count('.open'),4)
 await key('Home');await visibleCount('all');await key('Enter')
 assert.equal(await count('.open'),10)
 await p.tap('nav a[href*=drift]');await shown('.trend')
 assert.equal(await count('.shift:visible'),0)
 for(const name of ['all','drifted','unknown','clean'])await visibleCount(name)
 await open();await verdict('Drifted')
 await p.tap('#back');await shown('.trend')
 await p.tap('[data-group=unknown]');await open(1);await verdict('Unknown')
 console.log('Round 1: risk, findings on all tabs, CF ink, neutral completion, touch and keyboard filter counts OK')
 console.log('Keyboard, filters, empty recovery, IDs, paging, browser history, touch, overview/detail checks OK')
}

async function roundTwo(p,load,click){
 const text=s=>p.locator(s).first().innerText()
 const go=async (s,dest)=>{await click(s);await p.waitForSelector(dest)}
 const latest='[data-latest=drift]',run='[data-latest=run]'
 const stats=s=>p.locator(s+' .status').allTextContents()
 const history=async()=>{
   await click('[data-pane=history]')
   const overflow=await p.evaluate(()=>[...document.querySelectorAll('.detailtitle,.newer-link,.hist-row,.hist-flags,.hist-type')].filter(el=>el.scrollWidth>el.clientWidth+1).map(el=>[el.className,el.scrollWidth-el.clientWidth]))
   assert.deepEqual(overflow,[])
 }
 const checkList=async focus=>{
   await go('#back','.trend')
   assert.equal(await p.inputValue('#search'),'network')
   assert.equal(await p.inputValue('[data-filter=env]'),'staging')
   assert.equal(await p.getAttribute('[data-act=filters]','aria-expanded'),'true')
   assert.equal(await p.getAttribute('[data-group=unknown]','aria-pressed'),'true')
   assert.equal(await p.locator('tbody tr').count(),1)
   assert.match(await text('tbody .source'),/#216/)
   assert(await p.evaluate(s=>document.activeElement.matches(s),focus))
 }
 for(const [file,w] of [['index',1280],['openci-tf',390],['openci-pulumi',1280],['openci-cf',1280],['openci-cf',390]]){
   await p.setViewportSize({width:w,height:w===390?844:800})
   await load(file);await click('[data-layout=list]')
   await p.fill('#search','payments');await click('[data-group=risk]')
   assert.equal(await p.locator('tbody tr').count(),1)
   if(file==='index'||file==='openci-tf')assert.equal(await text('.risk'),'1 to destroy')
   await go('nav a[href*=drift]','.trend')
   await click('[data-group=unknown]');await p.fill('#search','network')
   await click('[data-act=filters]');await p.selectOption('select[data-filter=env]','staging')
   await go('.strip a',latest)
   assert.match(await text('.verdict'),/Historical check/)
   assert.deepEqual(await stats('.verdict'),['Clean','Completed'])
   assert.deepEqual(await stats(latest),['Unknown','Failed'])
   assert.match(await text(latest),/#216/)
   assert.match(await text('.banner'),/Dec 26/)
   assert.match(await text('.next'),/#216 failed/)
   assert(!/No drift to address|No apply is needed/.test(await text('.next')))
   await click('.next button')
   const summary=await p.evaluate(()=>window.testCopy)
   assert.match(summary,/Historical check.*Dec 26/)
   assert.match(summary,/Latest drift check.*#216.*Unknown.*Failed/)
   await click('[data-pane=record]');assert.deepEqual(await stats(latest),['Unknown','Failed'])
   await history()
   assert.match(await text('.hist-row[aria-current]'),/Viewing/)
   assert.match(await text('.hist-row[aria-current]'),/#198/)
   assert.deepEqual(await stats('.hist-row[aria-current]'),['Clean','Completed'])
   assert.deepEqual(await stats('.history a:has-text("#216")'),['Unknown','Failed'])
   assert.match(await text('.history a:has-text("#216")'),/Latest drift check/)
   await go(latest,'.verdict .bad')
   assert.deepEqual(await stats('.verdict'),['Unknown','Failed'])
   assert.equal(await p.locator('.newer-link').count(),0)
   await checkList('.strip a:first-child')
   await go('.open','.verdict .bad');await history()
   await go('.history a:has-text("Plan"):has-text("#204")','.operations')
   assert.equal(await text('#back'),'Back to Drift')
   assert.match(await text('.banner'),/Plan expired/)
   assert.match(await text('.next'),/fresh plan/)
   assert.deepEqual(await stats(latest),['Unknown','Failed'])
   if(file==='openci-cf'){
     assert.match(await text('.operations'),/PrivateRoute/)
     assert.match(await text('.evidence'),/At plan time · AVAILABLE · Dec 27, 11:01:23 UTC/)
   }
   await checkList('.open')
   await go('nav a[href*=runs]','.run')
   assert.equal(await p.inputValue('#search'),'payments')
   assert.equal(await p.getAttribute('[data-group=risk]','aria-pressed'),'true')
   await go('.open','.verdict .warn');await history()
   await go('.history a:has-text("Drift")','.verdict .ok')
   assert.equal(await text('#back'),'Back to Runs')
   await p.keyboard.press('Escape');await p.waitForSelector('.run')
   assert.equal(await p.inputValue('#search'),'payments')
   await go('nav a[href*=drift]','.trend');await click('[data-act=clear]')
   await go('tr:has-text("#631") .strip a',run)
   assert.deepEqual(await stats(latest),['Clean','Completed'])
   assert.deepEqual(await stats(run),['Failed'])
   await history()
   assert.equal(await p.locator('.hist-latest').count(),2)
   assert.notEqual(await p.getAttribute(latest,'href'),await p.getAttribute(run,'href'))
   await go(latest,'[data-pane=evidence][aria-pressed=true]')
   assert.equal(await text('.selection-age'),'Latest drift check')
   assert.match(await text('.next'),/failed plan/)
   assert.equal(await p.locator(latest).count(),0)
   await go(run,'.verdict .bad')
   assert.equal(await text('#back'),'Back to Drift')
   console.log(file,w,'historical evidence, latest drift vs run, copy, PR #204, original context and focus OK')
 }
}

async function roundThree(p,load,click,snap){
 const key=k=>p.keyboard.press(k)
 const shown=s=>p.waitForSelector(s)
 const tap=s=>p.locator(s).first().tap()
 const verifyRow=async()=>{
   const row=await p.evaluate(()=>{
     const tr=document.activeElement.closest('tr')
     const box=tr.getBoundingClientRect()
     const root=document.querySelector('#preview')||document.scrollingElement
     return [tr.querySelector('.target').innerText,box.top,box.bottom,root.clientHeight,root.scrollTop]
   })
   assert(row[1]>=0&&row[2]<=row[3],JSON.stringify(row))
   return row
 }
 await tap('.shift.after');await tap('[data-group=failed]')
 const chip=p.locator('[data-act=clearGroup]')
 assert(!await chip.isVisible())
 await tap('.shift.before');await shown('[data-act=clearGroup]')
 assert.equal(await chip.innerText(),'Failed')
 assert.equal(await p.locator('.open').count(),4)
 await snap('mobile-filter')
 await tap('[data-act=filters]');assert(await chip.isVisible())
 await p.selectOption('[data-filter=execution]','Failed')
 await tap('.shift.before');await shown('[data-act=clearGroup]')
 await chip.tap()
 assert.equal(await p.getAttribute('[data-group=all]','aria-pressed'),'true')
 assert.equal(await p.inputValue('[data-filter=execution]'),'Failed')
 await tap('[data-act=clear]')
 await tap('nav a[href*=drift]');await shown('.strip')
 for(const width of [320,375,384,390]){
   await p.setViewportSize({width,height:844})
   const measurements=await p.evaluate(()=>[...document.querySelectorAll('.strip')].map(strip=>{
     const boxes=Array.from(strip.children,a=>a.getBoundingClientRect())
     return [boxes.length,boxes[0].width,boxes[0].height,boxes[1].left-boxes[0].right,boxes[3].right]
   }))
   for(const [n,w,h,gap,right] of measurements)assert(n===4&&w===40&&h===40&&gap>=4&&right<=width-10,width+': '+JSON.stringify(measurements))
   assert(await p.evaluate(()=>document.documentElement.scrollWidth===innerWidth))
 }
 const network='tr:has-text("#216")'
 const tile=p.locator(network+' .strip a').first()
 assert.match(await tile.getAttribute('aria-label'),/Dec 26/)
 const origin=await tile.getAttribute('data-check')
 await tile.tap();await shown('.newer-link')
 await tap('[data-pane=history]');await tap('.history a:has-text("Plan"):has-text("#204")');await shown('.operations')
 await tap('#back');await shown('.trend')
 assert(await tile.evaluate(el=>el===document.activeElement&&getComputedStyle(el).outlineWidth==='2px'&&getComputedStyle(el.closest('tr')).outlineStyle==='none'))
 assert.equal(await p.evaluate(()=>document.activeElement.dataset.check),origin)
 await verifyRow()
 await snap('mobile-checks')
 await tap(network+' .target small');await shown('.verdict .bad')
 assert.equal(await p.locator('.newer-link').count(),0)
 console.log('Round 3: 390px offscreen Failed chip with filters, touch check sizes and gaps at 320–390, Dec 26 → plan #204 → Back and latest row OK')
 await p.setViewportSize({width:1280,height:800})
 await load();await click('[data-layout=list]');await p.locator('main').focus()
 for(let i=0;i<9;i++){await key('ArrowDown');await verifyRow()}
 const catalog=await verifyRow()
 assert.match(catalog[0],/catalog.*dev/)
 await key('Enter');await shown('#pane');await key('Escape');await shown('.open')
 assert.deepEqual(await verifyRow(),catalog)
 await snap('tf-keyboard')
 for(let i=0;i<8;i++){await key('ArrowUp');await verifyRow()}
 console.log('Round 3: ninth row, complete after Escape, arrow up and down OK',catalog)
 await p.setViewportSize({width:728,height:740});await load('inline')
 const frame=async()=>{
   const values=await p.evaluate(()=>{
     const f=document.querySelector('#preview')
     return [f.clientHeight,f.scrollWidth,document.documentElement.scrollHeight,scrollY,[...document.fonts].filter(x=>x.status==='loaded').length,...[document.body,document.documentElement].map(el=>getComputedStyle(el).backgroundColor)]
   })
   assert.deepEqual(values,[740,728,740,0,2,'rgba(0, 0, 0, 0)','rgba(0, 0, 0, 0)'])
 }
 await frame();await snap('inline');await click('[data-layout=list]');await p.locator('main').focus()
 for(let i=0;i<9;i++){await key('ArrowDown');await verifyRow()}
 const remembered=await verifyRow()
 assert(remembered[4]>0)
 await key('Enter');await shown('#pane');await frame()
 assert.equal(await p.locator('#preview').evaluate(el=>el.scrollTop),0)
 await key('Escape');await shown('.open');assert.deepEqual(await verifyRow(),remembered)
 await p.locator('#preview').evaluate(el=>el.scrollTop=0)
 for(const product of ['tf','pulumi','cf']){
   if(product!=='tf'){
     await click('[data-act=switch]');await click('.products a[href*="/'+product+'/"]')
     await shown('html[data-product='+product+'] .trend')
     await click('nav a[href*=runs]');await shown('.run');await click('[data-layout=list]')
   }
   await click('[data-group=risk]');await click('.open');await shown('.operations');await frame()
   await click('[data-pane=record]');await frame()
   await click('nav a[href*=drift]');await shown('.strip');await frame()
   await click(network+' .strip a');await shown('.newer-link');await frame()
   await click('[data-pane=history]');await frame()
   await click('[data-latest=drift]');await shown('.verdict .bad');await frame()
   await key('Escape');await shown('.trend');await verifyRow();await frame()
 }
 const html=require('node:fs').readFileSync('inline.html','utf8')
 assert.doesNotMatch(html,/vh|vmin|vmax|\d[sld]?vb\b/i)
 await p.goto('about:blank')
 await p.setContent('<body style="margin:0"><iframe width="728" height="740" style="border:0;display:block" sandbox="allow-scripts"></iframe></body>')
 await p.locator('iframe').evaluate((el,content)=>el.srcdoc=content,html)
 const embed=p.frameLocator('iframe')
 await embed.locator('.tree').waitFor()
 await embed.locator('.expand').first().click()
 await embed.locator('.info .link').first().click()
 await embed.locator('#pane').waitFor()
 await embed.locator('#back').click()
 await embed.locator('.info:visible').waitFor()
 assert.equal(await embed.locator('.leaf .open').first().evaluate(el=>el===document.activeElement),true)
 await embed.locator('nav a[href*=drift]').click()
 await embed.locator('.sequence').waitFor()
 assert.deepEqual(await embed.locator('#preview').evaluate(el=>[innerWidth,innerHeight,el.scrollWidth,el.clientHeight,...[document.body,document.documentElement].map(node=>getComputedStyle(node).backgroundColor)]),[728,740,728,740,'rgba(0, 0, 0, 0)','rgba(0, 0, 0, 0)'])
 await embed.locator('tr:has-text("#216")').evaluate(el=>el.scrollIntoView({block:'start'}))
 const frameTile=embed.locator('tr:has-text("#216") .strip a').first()
 await frameTile.click()
 await embed.locator('#pane').waitFor()
 await embed.locator('#back').click()
 await embed.locator('.trend').first().waitFor()
 assert(await frameTile.evaluate(el=>el===document.activeElement&&el.getBoundingClientRect().top>=49&&document.querySelector('#mast').getBoundingClientRect().bottom===49))
 assert.equal(p.url(),'about:blank')
 console.log('Round 3: inline 728x740, transparent roots, both fonts, scrolling, return, all products, Runs, Drift, detail views and sandboxed srcdoc OK')
}

async function roundFour(p,load,click,snap){
 const key=k=>p.keyboard.press(k)
 const show=s=>p.waitForSelector(s)
 const chronology=async()=>{
   await show('.sequence')
   assert.equal(await p.locator('.sequence:visible').count(),1)
   assert.match(await p.innerText('.sequence'),/Older\s*Latest/)
   const aligned=await p.evaluate(()=>{
     const legend=document.querySelector('.sequence').getBoundingClientRect()
     return [...document.querySelectorAll('.strip')].every(strip=>{
       const first=strip.firstElementChild, last=strip.lastElementChild
       return Math.abs(first.getBoundingClientRect().left-legend.left)<2&&Math.abs(last.getBoundingClientRect().right-legend.right)<2
         &&strip.querySelectorAll('[aria-current]').length===1&&last.matches('[aria-current]')
         &&last.dataset.check===strip.closest('tr').dataset.key&&last.title.startsWith('Latest drift check')
         &&getComputedStyle(last).backgroundColor===getComputedStyle(last).color
     })
   })
   assert(aligned,'Latest check or chronology alignment')
 }
 await chronology()
 await p.setViewportSize({width:1024,height:800})
 await load('openci-pulumi');await click('[data-layout=list]')
 await snap('tablet')
 let wrapped=false
 const tablet=async width=>{
   await p.setViewportSize({width,height:800})
   const cells=await p.locator('.source').evaluateAll(all=>all.map(cell=>{
     const title=cell.querySelector('.truncate'),sha=cell.querySelector('.mono')
     const h=parseFloat(getComputedStyle(title).lineHeight)
     return {pr:title.textContent,cut:title.scrollHeight>title.clientHeight+1,lines:Math.round(title.clientHeight/h),
       commit:sha.textContent,over:cell.scrollWidth>cell.clientWidth+1||sha.getBoundingClientRect().right>cell.getBoundingClientRect().right}
   }))
   const issues=cells.filter(c=>c.cut||c.lines>2||c.over||c.commit.length!==7)
   assert.deepEqual(issues,[],'PR text at '+width+' '+JSON.stringify(issues))
   assert.equal(await p.evaluate(()=>document.documentElement.scrollWidth),width)
   wrapped ||= cells.some(c=>c.lines===2)
 }
 const widths=[761,768,820,940,1024,1120,1180]
 for(const width of widths)await tablet(width)
 assert(wrapped,'Second title line exercised in Runs');wrapped=false
 await click('nav a[href*=drift]');await show('.trend')
 for(const width of widths){await tablet(width);await chronology()}
 assert(wrapped,'Second title line exercised in Drift')
 await click('tr:has-text("#216") .strip a');await show('.newer-link')
 await key('Escape');await show('.trend')
 assert(await p.evaluate(()=>document.activeElement.matches('.strip a:first-child:not([aria-current])')&&getComputedStyle(document.activeElement).outlineWidth==='2px'))
 await chronology()
 await p.setViewportSize(mobile)
 await load('openci-cf')
 await click('nav a[href*=drift]');await show('.trend')
 await chronology()
 await snap('cf-mobile-drift')
 await p.locator('tr:has-text("#216")').evaluate(el=>el.scrollIntoView({block:'start'}))
 await snap('cf-mobile-scrolled')
 const pinned=async view=>{
   const info=await p.evaluate(()=>{
     const mast=document.querySelector('#mast'),product=document.querySelector('.mast .product'),selected=document.querySelector('nav [aria-current]')
     const pos=el=>[el.getBoundingClientRect().top,el.getBoundingClientRect().bottom]
     return {product:product.innerText,view:selected.innerText,header:pos(mast),name:pos(product),mark:pos(product.querySelector('.native')),tab:pos(selected),search:pos(document.querySelector('.search'))}
   })
   assert.equal(info.product,'CloudFormation')
   assert.equal(info.view,view)
   assert.equal(info.header[1],49)
   assert(info.search[1]<0)
   for(const pair of [info.name,info.mark,info.tab])assert(pair[0]>=0&&pair[1]<=49,JSON.stringify(info))
 }
 await pinned('Drift')
 const check=p.locator('tr:has-text("#216") .strip a')
 const verifySelected=async i=>{
   const focus=await check.nth(i).evaluate(a=>[a===document.activeElement,getComputedStyle(a).outlineWidth,a.hasAttribute('aria-current')])
   assert.deepEqual(focus,[true,'2px',i===3])
   await chronology()
 }
 await check.first().tap();await show('.newer-link')
 await click('[data-latest=drift]');await show('.verdict .bad')
 await click('#back');await show('.trend')
 await verifySelected(0);await pinned('Drift')
 await check.last().tap();await show('.verdict .bad')
 await key('Escape');await show('.trend')
 await verifySelected(3);await pinned('Drift')
 await click('nav a[href*=runs]');await show('.run');await click('[data-layout=list]');await p.locator('main').focus()
 const visible=async()=>{
   const rect=await p.evaluate(()=>{
     const box=document.activeElement.closest('tr').getBoundingClientRect()
     return [box.top,box.bottom,document.querySelector('#mast').getBoundingClientRect().bottom]
   })
   assert(rect[0]>=rect[2]&&rect[1]<=844,JSON.stringify(rect))
 }
 for(let i=0;i<9;i++){await key('ArrowDown');await visible()}
 await pinned('Runs')
 for(let i=0;i<5;i++){await key('ArrowUp');await visible()}
 await key('Enter');await show('#pane');await key('Escape');await show('.run');await visible()
 await key('/');assert((await p.locator('#search').boundingBox()).y>=49)
 await p.locator('nav a').last().focus()
 await key('Tab')
 assert((await p.locator(':focus').boundingBox()).y>=0,'Utility focus behind header')
 console.log('Pinned phone header, full rows, check order and independent return focus OK')
}

// Compare both layouts against each other on every page. Exercise the actual
// disclosure controls, keyboard focus, local history and the sandboxed preview.
async function mapChecks(p,load,click){
 const ready=sel=>p.waitForSelector(sel)
 const visible=sel=>p.locator(sel+':visible').count()
 const ids=()=>p.locator('[data-key]').evaluateAll(nodes=>nodes.map(node=>node.dataset.key).sort())
 const action=async(selector,dest)=>{await click(selector);await ready(dest)}
 const key=k=>p.keyboard.press(k)
 const geometry=async()=>{
   await p.evaluate(async()=>{await document.fonts.ready;await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))})
   const issues=await p.evaluate(()=>{
     const rect=el=>el.getBoundingClientRect()
     const all=selector=>[...document.querySelectorAll(selector)]
     const problems=[]
     const root=document.querySelector('#preview')||document.scrollingElement
     if(root.scrollWidth>innerWidth||document.documentElement.scrollWidth>innerWidth)problems.push('width')
     for(const el of all('.tree,.repo-node,.leaf,.leaf-line,.out,.mast,.dialog,.panes,.info,.info dd,.controls,.filters,.record dd,.timeline,.operations,.history,.help,.summary,td,.newer-link,.hist-row')){
       if(el.clientWidth&&el.scrollWidth>el.clientWidth+1)problems.push(['overflow',el.className,el.scrollWidth-el.clientWidth])
     }
     function overlaps(a,b){
       return a.width&&b.width&&a.right>b.left+.5&&b.right>a.left+.5&&a.bottom>b.top+.5&&b.bottom>a.top+.5
     }
     const svg=document.querySelector('.wires')
     if(svg){
       const origin=rect(svg)
       const paths=all('.wires path')
       const openGroups=all('.branch:has(ul:not([hidden]))')
       if(paths.length!==1+openGroups.length)problems.push('branch count')
       // A dashed stroke may end in a gap. Test the geometry of the underlying line.
       const reaches=(path,x,y)=>{
         const length=path.getTotalLength()
         for(let t=0;t<length+1;t++){
           const point=path.getPointAtLength(t)
           if(Math.hypot(point.x-x,point.y-y)<2)return true
         }
         return false
       }
       for(const branch of all('.branch')){
         const button=branch.querySelector('button')
         const repo=branch.querySelector('code').textContent
         if(button.dataset.repository!==repo||Number(button.querySelector('b').innerText)!==branch.querySelectorAll('.leaf').length)problems.push(['repo',repo])
         if(!button.querySelector('.bar i').offsetHeight)problems.push('empty repository bar')
         if(branch.querySelector('ul').hidden!==(button.getAttribute('aria-expanded')==='false'))problems.push('disclosure mismatch')
       }
       for(const node of all('.repo-node,.leaf')){
         const box=rect(node)
         if(!box.width)continue
         const path=paths[node.matches('.repo-node')?0:1+openGroups.indexOf(node.closest('.branch'))]
         const x=box.left-origin.left,y=box.top+box.height/2-origin.top
         // Each drawn path must actually reach its node's entry dot.
         if(!path||!reaches(path,x,y))problems.push(['disconnected',x,y])
         if(node.matches('.leaf')){
           const boxes=['.leaf-name','.meta','.identity .status','.out','.expand'].map(s=>rect(node.querySelector(s)))
           for(let i=0;i<boxes.length;i++)for(let j=i+1;j<boxes.length;j++){
             if(overlaps(boxes[i],boxes[j]))problems.push(['overlap',node.dataset.key,i,j])
           }
         }
       }
     }
     return problems
   })
   assert.deepEqual(issues,[],JSON.stringify([p.viewportSize(),issues]))
 }
 for(const pr of ['tf','pulumi','cf']){
   await p.setViewportSize(desktop)
   await load('openci-'+pr)
   assert.equal(await p.getAttribute('html','data-theme'),'dark')
   assert.equal(await p.getAttribute('[data-layout=map]','aria-pressed'),'true')
   assert.equal(await visible('.leaf'),10)
   assert.equal(await visible('.repo-node'),5)
   assert.equal(await p.innerText('.root-node'),'10 runs · 5 repos')
   assert.equal(await p.innerText('.attention-count'),'5 need attention')
   assert.match(await p.locator('.leaf').first().innerText(),/#482/)
   assert.equal(await p.locator('.risk').first().innerText(),{tf:'1 to destroy',cf:'1 removal',pulumi:'1 delete'}[pr])
   await geometry()
   const allIds=[]
   for(let page=0;page<6;page++){
     if(page)await click('[data-goto="'+page+'"]')
     await geometry()
     const mapIds=await ids()
     allIds.push(...mapIds)
     await click('[data-layout=list]')
     assert.deepEqual(await ids(),mapIds)
     await geometry()
     await click('[data-layout=map]')
     assert.deepEqual(await ids(),mapIds)
   }
   assert.equal(allIds.length,51);assert.equal(new Set(allIds).size,51)
   await click('[data-goto="0"]')
   await click('[data-repository]')
   assert.equal(await visible('.leaf'),7)
   await geometry()
   await p.locator('main').focus()
   await key('ArrowDown')
   assert.equal(await p.evaluate(()=>document.activeElement.innerText),{tf:'infra/edge/prod',pulumi:'edge/prod',cf:'edge-prod'}[pr])
   await click('[data-repository]')
   await click('[data-info]')
   await geometry()
   await click('.info .copy')
   assert.equal(await p.evaluate(()=>window.testCopy),await p.locator('.info code').first().innerText())
   await action('.info .link','.banner')
   await key('Escape');await ready('.tree')
   assert(await p.evaluate(()=>document.activeElement.matches('.leaf .open')))
   assert.equal(await visible('.info'),1)
   await p.selectOption('#maporder','target-asc')
   assert.match(await p.locator('.leaf .open').first().innerText(),/billing/)
   await p.selectOption('[data-filter=repo]','acme/networking')
   assert.equal(await visible('.branch'),1)
   await click('[data-act=filters]');await p.selectOption('[data-filter=env]','staging')
   await p.fill('#search','#198')
   assert.equal(await visible('.leaf'),1)
   assert.match(await p.innerText('.leaf .out'),/Historical/)
   await click('[data-layout=list]');assert.equal(await p.getAttribute('[data-sort=target] >> ..','aria-sort'),'ascending')
   await click('[data-layout=map]')
   await action('.open','[data-latest=drift]')
   assert.deepEqual(await p.locator('[data-latest=drift] .status').allTextContents(),['Unknown','Failed'])
   await action('#back','.tree')
   assert.equal(await p.inputValue('#maporder'),'target-asc')
   assert.equal(await p.inputValue('#search'),'#198')
   assert.equal(await p.inputValue('[data-filter=env]'),'staging')
   await p.fill('#search','no match');await ready('.empty')
   await click('.empty button');assert.equal(await visible('.leaf'),10)
   await click('[data-act=theme]');assert.equal(await p.getAttribute('html','data-theme'),'light')
   await geometry()
   await action('.open','.review');await click('[data-pane=record]');await geometry()
   await click('[data-pane=history]');await geometry()
   await click('[data-act=guide]');await ready('dialog[open]');await geometry();await key('Escape')
   await action('nav a[href*=drift]','.strip')
   await geometry();assert.equal(await p.getAttribute('html','data-theme'),'light')
   await click('[data-act=theme]');assert.equal(await p.getAttribute('html','data-theme'),'dark')
   console.log(pr,'all 51 map/list records, sorting, filtering, node disclosure, return focus, light details and guide OK')
   for(const width of [390,728]){
     await p.setViewportSize({width,height:width===390?844:740})
     await load(width===390?'openci-'+pr:'inline')
     if(width===728&&pr!=='tf'){
       await click('[data-act=switch]');await action('.products a[href*="/'+pr+'/"]','html[data-product='+pr+'] .tree')
     }
     assert.equal(await p.getAttribute('.brand svg','data-animal'),animals[pr])
     assert.equal((await p.locator('.brand svg').boundingBox()).width,36)
     await geometry()
     await p.locator('.expand').first().tap()
     assert.equal(await p.getAttribute('.brand svg','data-animal'),animals[pr])
     assert.equal((await p.locator('.brand svg').boundingBox()).width,36)
     await geometry()
     await p.locator('.expand').first().tap()
     await p.locator('.open').first().focus()
     for(let i=0;i<8;i++)await key('ArrowDown')
     const row=()=>p.evaluate(()=>{
       const r=document.activeElement.closest('.leaf').getBoundingClientRect()
       return [document.activeElement.dataset.id,r.top,r.bottom,document.querySelector('#mast').getBoundingClientRect().bottom]
     })
     const before=await row()
     assert(before[1]>=before[3]&&before[2]<=p.viewportSize().height)
     await key('Enter');await ready('#pane');await key('Escape');await ready('.tree')
     assert.deepEqual(await row(),before)
     await click('[data-act=filters]');await p.selectOption('#ordering','target-asc');await geometry()
     await click('[data-group=risk]');assert.equal(await visible('.leaf'),2)
     await p.locator('.leaf .meta').first().tap();await ready('.banner')
     await geometry();await action('#back','.tree')
     await click('[data-act=theme]');await geometry()
     await click('[data-layout=list]');assert.equal(await visible('tbody tr'),2)
     await geometry()
   }
 }
}

// Compare the real switcher states and take the strip directly from their inline SVGs.
async function brandChecks(p,load,click,captures){
 await p.setViewportSize(desktop)
 await load()
 const tiles=[]
 const font=await p.evaluate(()=>[...document.styleSheets[0].cssRules].find(rule=>rule.style?.fontFamily==='inter').cssText)
 for(const theme of ['dark','light']){
   if(theme==='light')await click('[data-act=theme]')
   const palettes=[]
   for(const [pr,animal] of Object.entries(animals)){
     await click('[data-act=switch]')
     await click('.products a[href*="/'+pr+'/"]')
     await p.waitForSelector('html[data-product="'+pr+'"] .brand svg[data-animal="'+animal+'"]')
     await p.mouse.move(0,0)
     await p.evaluate(()=>document.fonts.ready)
     assert.equal(await p.getAttribute('html','data-theme'),theme)
     assert.equal(await p.locator('.mascot').count(),1)
     assert.equal(await p.getAttribute('.switcher>button .native use','href'),'#i-'+pr)
     assert.equal(await p.getAttribute('#i-github path','fill'),'currentColor')
     await p.locator('.repo select').focus()
     await p.keyboard.press('Tab')
     assert(await p.locator('.filter:focus-visible').count())
     const state=await p.evaluate(()=>{
       const $=s=>document.querySelector(s)
       const style=s=>getComputedStyle($(s))
       function luminance(rgb){
         const [r,g,b]=rgb.match(/[0-9.]+/g).map(value=>Number(value)/255).map(c=>c<=.04045?c/12.92:((c+.055)/1.055)**2.4)
         return r*.2126+g*.7152+b*.0722
       }
       function contrast(fg,bg){
         const a=luminance(fg)+.05,b=luminance(bg)+.05
         return Math.max(a/b,b/a)
       }
       const color=s=>style(s).color
       const bg=s=>style(s).backgroundColor
       const root=style('html')
       const ratios={}
       for(const s of ['.root-node','.layout [aria-pressed=true]','.tabs [aria-pressed=true] span','nav [aria-current]']){
         ratios[s]=contrast(color(s),bg(s))
       }
       ratios.github=contrast(color('.repo svg use'),bg('.repo select'))
       ratios.focus=contrast(style('.filter').outlineColor,bg('.leaf'))
       ratios.time=contrast(color('.meta'),bg('.leaf'))
       const mark=$('.brand svg')
       return {
         name:$('.product-name').firstChild.textContent,svg:mark.outerHTML,width:mark.getBoundingClientRect().width,
         bg:bg('.rail'),color:color('.brand'),ratios,
         identity:[bg('.rail'),bg('.leaf'),bg('nav [aria-current]'),bg('.root-node'),style('.trunk').stroke,style('.twig').stroke],
         statuses:['--ok','--warn','--bad','--blue','--neutral'].map(k=>root.getPropertyValue(k))
       }
     })
     assert.equal(state.name,productNames[pr])
     assert.equal(state.width,48)
     for(const [part,ratio] of Object.entries(state.ratios))assert(ratio>=4.5,[pr,theme,part,ratio].join(' '))
     if(theme==='dark')tiles.push(state)
     palettes.push(state)
   }
   for(const i of palettes[0].identity.keys())assert.equal(new Set(palettes.map(s=>s.identity[i])).size,3)
   for(const s of palettes)assert.deepEqual(s.statuses,palettes[0].statuses)
   console.log(theme,'product switching, independent palettes, shared statuses, contrast OK. GitHub ratios',palettes.map(s=>s.ratios.github.toFixed(1)))
 }
 await p.goto('about:blank')
 await p.setViewportSize({width:720,height:176})
 await p.setContent(`<!doctype html><meta charset="utf-8"><style>
  ${font}
  body{margin:0;display:grid;grid-template-columns:repeat(3,1fr);font:630 16px/22px inter,sans-serif;letter-spacing:-.025em}
  section{display:flex;flex-direction:column;gap:12px;height:176px;align-items:center;justify-content:center}
  section+section{box-shadow:inset 1px 0 #fff1}
  svg{width:90px;height:90px}
 </style>${tiles.map(({svg,name,bg,color})=>`<section style="background:${bg};color:${color}">${svg}${name}</section>`).join('')}`)
 await p.evaluate(()=>document.fonts.ready)
 assert.equal(await p.locator('section svg').count(),3)
 const path=captureDir+'/mascots.png'
 await p.screenshot({path})
 captures['mascots.png']={source:'index.html',view:'Product comparison',theme:'dark',...p.viewportSize(),sha256:digest(path)}
 await p.setViewportSize(desktop)
}

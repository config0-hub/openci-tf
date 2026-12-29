// Group only the sorted page, so List and Map always show the same records.
function runMap(page){
  const groups=new Map()
  for(const run of page){
    if(!groups.has(run.repo))groups.set(run.repo,[])
    groups.get(run.repo).push(run)
  }
  const n=page.filter(r=>r.attention).length
  return `<section class="tree" aria-label="Run history by repository">
    <svg class="wires" aria-hidden="true"></svg>
    <div class="tree-head">
      <h2 class="root-node">${ico('layers',20)}${page.length} run${page.length===1?'':'s'} · ${groups.size} repo${groups.size===1?'':'s'}</h2>
      <div class="legend"><span>Repository</span><span>Run</span></div>
      <span class="attention-count">${n} need${n===1?'s':''} attention</span>
    </div>
    ${[...groups].map(([repo,runs],i)=>repository(repo,runs,i)).join('')}
  </section>`
}
function repository(repo,runs,i){
  const collapsed=state.collapsed.has(repo)
  // Historical evidence stays separate from the current state of a target.
  const tally=new Map()
  for(const r of runs){
    const label=r.failed?'Failed':warningLabel(r)||r.finding||r.execution
    const color=r.failed?'bad':warningLabel(r)?'warn':historicalCheck(r)&&r.finding==='Clean'?'neutral':direction[label]
    const key=historicalCheck(r)?'Historical · '+label:label
    if(!tally.has(key))tally.set(key,{color,count:0})
    tally.get(key).count++
  }
  const summary=[...tally].map(([key,v])=>key+' × '+v.count).join(', ')
  return `<section class="branch" aria-label="${repo}">
    <h3><button class="repo-node" data-repository="${repo}" aria-expanded="${!collapsed}" aria-controls="repo-${i}" title="${summary}">
      <span class="repo-head">${ico('folder',19)}<span class="repo-label">Repository</span><b>${runs.length}</b>${ico('chevron-down',16)}</span>
      <code>${repo}</code>
      <span class="bar" role="img" aria-label="${summary}">${[...tally.values()].map(v=>`<i style="flex:${v.count}" class="${v.color}"></i>`).join('')}</span>
    </button></h3>
    <ul class="leaves" id="repo-${i}" ${collapsed?'hidden':''}>${runs.map(leaf).join('')}</ul>
  </section>`
}
function leaf(r){
  const expanded=state.expanded.has(r.short)
  return `<li class="leaf" data-key="${r.short}">
    <div class="leaf-line">
      <div class="run">
        <div class="identity"><span class="leaf-name">${rowIcon(r)}${runLink(r,r.target)}</span>${status(r.execution)}</div>
        <div class="meta">
          <strong>${r.verb}</strong><span>${ico('git-pull-request',13)}#${r.pr}</span>
          <span class="mono" title="${r.sha}">${ico('git-commit-horizontal',14)}${r.sha.slice(0,7)}</span>
          <time title="${runDate(r)}">${ago(r.time)}</time>
        </div>
      </div>
      <div class="out">${result(r)}</div>
      <button class="expand" aria-expanded="${expanded}" aria-controls="info-${r.short}" aria-label="Run info for ${r.target}, ${r.short}" data-info="${r.short}">Info ${ico('chevron-down',16)}</button>
    </div>
    <div id="info-${r.short}" class="info" ${expanded?'':'hidden'}>
      <dl>${fact('Pull request',`#${r.pr} · ${esc(r.title)} · ${r.actor}`)}
        ${fact('Run ID',`<code>${r.id}</code>${copy(r.id,'run ID')}`)}
        ${fact('Region',r.region)}${fact('Started',runDate(r)+' · '+duration(r.seconds)+(r.running?'+':''))}
      </dl>
      <a class="link" href="${url(r.short)}">View run ${ico('arrow-right',15)}</a>
    </div>
  </li>`
}
function toggleNode(b){
  const repo=b.dataset.repository
  const items=repo?state.collapsed:state.expanded
  const key=repo||b.dataset.info
  const open=b.getAttribute('aria-expanded')==='false'
  b.setAttribute('aria-expanded',String(open))
  document.getElementById(b.getAttribute('aria-controls')).hidden=!open
  if(repo ? !open : open)items.add(key)
  else items.delete(key)
  drawMap()
}

// Connect real node positions after a disclosure, wrap, font load or resize.
// A single SVG below the controls keeps the dots, bends and dashes aligned.
const mapObserver=new ResizeObserver(drawMap)
function disconnectMap(){mapObserver.disconnect()}
function connectMap(){
  drawMap()
  document.querySelectorAll('.tree,.branch,.leaf,.repo-node,.leaf-line').forEach(node=>mapObserver.observe(node))
}
function drawMap(){
  const svg=$('.wires')
  if(!svg)return
  const {left,top}=svg.getBoundingClientRect()
  const box=el=>{
    const r=el.getBoundingClientRect()
    return {x:r.left-left,y:r.top-top+r.height/2,right:r.right-left,bottom:r.bottom-top,width:r.width}
  }
  const root=box($('.root-node')), groups=[...document.querySelectorAll('.branch')]
  const repos=groups.map(group=>box(group.querySelector('.repo-node')))
  const stacked=matchMedia('(max-width:679px)').matches
  const bend=stacked?9:14
  const path=(d,kind)=>`<path class="${kind}" d="${d}"/>`
  const branch=(x,p)=>`M${x} ${p.y-bend}q0 ${bend} ${bend} ${bend}H${p.x}`
  const stem=(x,y,nodes)=>`M${x} ${y}V${nodes.at(-1).y-bend}`+nodes.map(p=>branch(x,p)).join('')
  const x=root.x+Math.min(26,(repos[0].x-root.x)/2)
  let d=path(stem(x,root.bottom,repos),'trunk')
  groups.forEach((group,i)=>{
    if(group.querySelector('ul').hidden)return
    const repo=repos[i], leaves=[...group.querySelectorAll('.leaf')].map(box)
    const first=leaves[0]
    if(stacked){
      d+=path(stem(repo.x+(first.x-repo.x)/2,repo.bottom,leaves),'twig')
      return
    }
    const mid=(repo.right+first.x)/2
    const line=`M${repo.right} ${repo.y}C${mid} ${repo.y} ${mid} ${first.y} ${first.x} ${first.y}`
    if(leaves.length===1){d+=path(line,'twig');return}
    // Fork off the repository's midpoint. The first row may be taller when open.
    const delta=first.y-repo.y
    if(delta>bend*2){
      d+=path(`M${repo.right} ${repo.y}H${mid-bend}q${bend} 0 ${bend} ${bend}`+stem(mid,repo.y+bend,leaves),'twig')
    }else{
      d+=path(line+`M${mid-bend} ${repo.y}q${bend} 0 ${bend} ${bend}`+stem(mid,repo.y+bend,leaves.slice(1)),'twig')
    }
  })
  svg.innerHTML=d
}

const fact=(name,value)=>`<div><dt>${name}</dt><dd>${value}</dd></div>`
const coded=(name,value)=>fact(name,`<code>${value}</code>${copy(value,name)}`)
const nativeOperation=r=>r.drift?byProduct('Drift plan','Refresh preview','Stack drift detection'):byProduct('Terraform plan','Pulumi preview','Change set')
const failure=r=>r.drift?byProduct('The provider could not read the remote state.','Access denied during the refresh preview.','Stack drift detection failed.'):byProduct('Terraform validation failed. The worker policy references an undeclared role in iam.tf.','Pulumi preview failed. Inspect the pinned Python program and dependencies privately.','Template validation failed. The worker policy references an undefined logical ID.')
// The latest run can be a plan. Only another drift check can supersede drift evidence.
function newerRecords(r){
  const check=latestDrift(r),run=latestRun(r)
  const newer=[]
  if(check&&check.time>r.time)newer.push(check)
  if(run!==check&&run!==r)newer.push(run)
  return newer
}
function pair(r){
  return (findingLabel(r)?finding(r):'')+status(r.execution)
}
function recency(r){
  if(r===latestRun(r))return ''
  const label=r.plan?'Historical plan':historicalCheck(r)?'Historical check':'Latest drift check'
  return `<span class="selection-age">${ico(r===latestDrift(r)?'radar':'history',15)}${label}</span>`
}
function newerLinks(r){
  const newer=newerRecords(r)
  if(!newer.length)return ''
  return `<div class="newer">${newer.map(t=>`<a class="newer-link" data-latest="${t.drift?'drift':'run'}" href="${url(t.short)}">
    <strong>${t.drift?'Latest drift check':'Latest run · Plan'}</strong>
    <span class="newer-pr">PR #${t.pr}</span>
    <span class="outcomes">${pair(t)}</span>
    <time>${runDate(t)}</time>
    <span class="jump">View ${t.drift?'check':'run'} ${ico('arrow-right',15)}</span>
  </a>`).join('')}</div>`
}
function detail(r){
  const title=r.drift?'Drift check':'Plan'
  $('#content').innerHTML=`<article class="frame detail">
   <div class="crumb"><a class="link" href="${url()}" id="back">${ico('arrow-left',16)}Back to ${isDrift()?'Drift':'Runs'}</a><span class="runid">Run ID <code title="${r.id}">${r.id.length>25?r.short+'…'+r.id.slice(-6):r.id}</code>${copy(r.id,'run ID')}</span></div>
   <div class="detailtitle">
    ${rowIcon(r)}<h1>${title}<span class="divide">/</span>${r.target}</h1>
    <div class="verdict${historicalCheck(r)?' past-result':''}">${recency(r)}${pair(r)}</div>
    <div class="runwhen">${ico('clock-3')}${formatDay(r.time)}, 2026 · ${clock(r.time)} UTC</div>
   </div>
   ${newerLinks(r)}
   <dl class="facts panel">
    ${fact('Repository',`${ico('github')}${r.repo}`)}
    ${fact('Pull request',`${ico('git-pull-request')}<b>#${r.pr}</b> ${r.title}`)}
    ${fact('Commit',`<code title="${r.sha}">${r.sha.slice(0,8)}</code>${copy(r.sha,'commit SHA')}`)}
    ${fact('AWS account',r.account)}
    ${fact('Region',r.region)}
   </dl>
   <div class="detailgrid">
    <section class="panel review"><div class="panes" role="group" aria-label="Run information">
      <button data-pane="evidence">${r.drift?'Drift evidence':byProduct('Plan changes','Preview','Change set')}</button>
      <button data-pane="record">Run details</button>
      <button data-pane="history">Target history</button>
    </div><div id="pane"></div></section>
    <aside><section class="panel timeline"><div class="sectionhead"><h2>Timeline</h2><span>${ico('timer',15)}${duration(r.seconds)}${r.running?'+':''}</span></div>${timeline(r)}</section>
      ${nextStep(r)}</aside>
   </div>
  </article>`
  showPane('evidence')
}
function showPane(key){
  document.querySelectorAll('[data-pane]').forEach(b=>b.setAttribute('aria-pressed',b.dataset.pane===key))
  $('#pane').innerHTML=({evidence,record,history:targetHistory})[key](current)
}
function timeline(r){
  const stages=[
    ['PR command accepted',0,'ok',r.command],
    [byProduct('Terraform initialized','Stack verified','Stack identified'),Math.floor(r.seconds*.15),'ok'],
    [byProduct('Validate configuration','Check deployment state','Validate target'),Math.floor(r.seconds*.33),'ok'],
    [nativeOperation(r),Math.floor(r.seconds*.42),'ok'],
    ['Check completed',r.seconds,'ok']
  ]
  if(r.drift&&product==='cf')stages[2][0]='Drift detection requested'
  if(r.failed||r.running){
    stages.pop()
    if(r.failed&&r.plan&&product==='tf')stages.pop()
    const last=stages[stages.length-1]
    last[0]+=r.failed?' failed':' in progress'
    last[1]=r.failed?r.seconds:last[1]
    last[2]=r.failed?'bad':'busy'
  }else stages.at(-1)[0]=r.drift?'Check completed':byProduct('Plan completed','Preview completed',r.ops.length?'Change set available':'No changes reported')
  return `<ol>${stages.map(([text,sec,kind,code])=>`<li class="${kind}"><span class="sig">${ico(kind==='busy'?'loader-circle':kind==='bad'?'x':'check',kind==='busy'?16:12)}</span><div>${text}${code?`<code>${code}</code>`:''}</div><time>${clock(r.time+sec*1000)}</time></li>`).join('')}</ol>`
}
function nextStep(r){
  let title='Review on GitHub',text='Check the target and pinned commit, then obtain the required reviews on PR #'+r.pr+'.'
  const check=latestDrift(r),run=latestRun(r),older=historicalCheck(r)
  if(older){
    title='Review the latest drift check'
    const latest=check.failed?'failed. Drift is unknown.':check.finding==='Unknown'?'returned no conclusive finding.':check.finding==='Drifted'?'found drift.':'reported no differences.'
    text=`This result applies only to the check on ${formatDay(r.time)}. The newer check on PR #${check.pr} ${latest}`
    if(run!==check&&run.failed)text+=` A subsequent plan on PR #${run.pr} failed.`
  }
  else if(r.drift&&run.failed&&run!==r){
    title='Review the failed plan'
    text=`This drift check predates the failed plan on PR #${run.pr}. Investigate that failure before considering a change.`
  }
  else if(r.failed||r.finding==='Unknown'){title='Resolve the check';text='Investigate the missing evidence and request another check on the PR. Treat the result as unknown until a check returns a finding.';if(r.plan)text='Fix the reported error and request a fresh plan on the PR before considering any change.'}
  else if(r.running){title='Wait for the plan';text='Review the completed result on the PR before requesting any change. This sample is paused.'}
  else if(r.expired){title='Request a fresh plan';text='This preview has expired. Request another plan at the current PR head and review it before proceeding.'}
  else if(r.plan&&run!==r){
    title='Review newer activity'
    text='Later runs exist for this target. Review the latest evidence and request a fresh plan at the current PR head.'
  }
  else if(r.drift){title=r.finding==='Clean'?'Latest drift check was clean':'Investigate the drift';text=r.finding==='Clean'?'The check found no differences in its scope. Review a fresh plan before changing infrastructure.':'Reconcile the differences with the target owner. Request a fresh '+byProduct('plan','preview','change set')+' on PR #'+r.pr+' before any change.'}
  else if(!r.ops.length){title='No changes proposed';text='No apply is needed for this plan. Plan again if the PR head changes.'}
  else if(r.risk)text=byProduct(r.i===0?'Check for queued messages and active consumers before retiring the queue.':'Check which roles still depend on the policy before removing it.','Check the proposed delete and review the pinned Python.','Review the removal, dependencies and deletion policy.')+' Verify the target and commit on PR #'+r.pr+'.'
  const review=[
    r.repo+' #'+r.pr+' · '+r.title,
    (older?'Historical check':r.plan&&r!==run?'Historical plan':r.verb)+' · '+r.target+' · '+runDate(r),
    r.drift?'Drift: '+r.finding:r.failed||r.running?'No final plan':operationNames[product].map((name,i)=>product==='tf'&&i===2?deletionLabel(r.totals[i]):name+' '+r.totals[i]).join(', '),
    'Execution: '+r.execution,r.expired?'Expired plan':'',
    ...newerRecords(r).map(t=>[t.drift?'Latest drift check':'Latest run (plan)','PR #'+t.pr,runDate(t),findingLabel(t),t.execution].filter(Boolean).join(' · ')),
    'AWS '+r.account+' · '+r.region,'Commit '+r.sha,'Run '+r.id,'OpenCI · offline sample'
  ].filter(Boolean).join('\n')
  return `<section class="panel next"><h2>${title}</h2><p>${text}</p>${r.drift&&product==='pulumi'?'<p>Earlier tokens may still be valid.</p>':''}${r.plan&&r===run&&r.ops.length&&!r.expired?'<p>Apply requires a PR request and a separate token confirmation within 10 minutes.</p>':''}
    <button class="link" data-copy="${esc(review)}">${ico('copy',15)}Copy review summary</button></section>`
}
function record(r){
  const stateUrl='s3://openci-tf-state-'+r.account+'/targets/'+r.repo+'/'+r.folder+'.tfstate'
  const tf=coded('State target',stateUrl)
  const pulumi=coded('Project / stack',r.stack)+coded('Backend','pulumistate/'+r.name)
  const cf=coded('Stack ARN',r.arn)+(r.plan&&r.ops.length?coded('Change set ARN',r.arn.replace('stack/'+r.slug,'changeSet/openci-'+r.short).replace(/[^/]+$/,[8,4,4,4,12].map((n,i)=>hex(r.i+232+i,n)).join('-'))):'')
  const files=product==='tf'&&!r.running&&!r.failed?fact('Recorded artifacts',`<code>manifest.json · init.out · validate.out · tf/plan.out${r.drift?'':' · tf/plan.tfplan · tf/plan-metadata.json'}</code>`):''
  return `<dl class="record${historicalCheck(r)?' past-result':''}">${coded('Run ID',r.id)}${coded('Pinned commit',r.sha)}${coded('Command',r.command)}${fact('Requested by',r.actor+' on PR #'+r.pr)}${coded('Folder',r.folder)}${byProduct(tf,pulumi,cf)}${files}${fact('Environment',r.env)}${fact('Started',formatDay(r.time)+', 2026 · '+clock(r.time)+' UTC')}${findingLabel(r)?fact(r.drift?'Drift':'Plan risk',finding(r)):''}${fact('Execution',status(r.execution))}</dl>`
}
function targetHistory(r){
  const run=latestRun(r),check=latestDrift(r)
  return `<div class="history"><h2>${r.target}</h2>${rows.filter(t=>t.i===r.i).map(t=>{
    const latest=t===check?'Latest drift check':t===run?'Latest run':''
    const content=`<span class="hist-type">${rowIcon(t)}${t.verb}<code>${t.short}</code></span>
      <span class="hist-flags${historicalCheck(t)?' past-result':''}">${pair(t)}</span>
      <span class="hist-pr">#${t.pr}</span><time title="${runDate(t)}">${ago(t.time)}</time>
      ${latest?`<small class="hist-latest">${latest}</small>`:''}`
    return t===r?`<div class="hist-row" aria-current="true">${content}<b>Viewing</b></div>`:`<a class="hist-row" href="${url(t.short)}">${content}${ico('chevron-right')}</a>`
  }).join('')}</div>`
}
function evidence(r){
  const cf=product==='cf',pulumi=product==='pulumi'
  let kind='',icon='info',label='',explanation=''
  if(r.failed||r.finding==='Unknown'){
    kind=r.failed?'bad':'neutral';icon='circle-alert'
    label=r.drift?'Drift unknown':byProduct('Validation failed','Preview failed','Invalid template')
    explanation=(r.failed?failure(r):'The run completed without an authoritative drift result.')+(r.drift?' This check cannot establish whether the target is clean.':' No usable plan was produced.')
  }else if(r.running){
    label=nativeOperation(r)+' in progress';icon='loader-circle';kind='busy'
    explanation='The final change summary is not available yet. This offline snapshot shows the run at '+clock(snapshot)+' UTC.'
  }else if(r.drift){
    const changed=r.finding==='Drifted'
    kind=changed?'warn':'ok';icon=changed?'triangle-alert':'circle-check'
    label=changed?'Drift detected':'No drift detected'
    explanation=byProduct(changed?'The drift plan found differences. It cannot be applied.':'The drift check explicitly reported no differences.',changed?'The refresh preview found differences between AWS and recorded state. No drift was repaired.':'The refresh preview found no differences in the managed resources.',changed?'CloudFormation reported a difference in the stack. The check completed.':'CloudFormation reported the stack in sync for the resources it checked.')
  }else if(r.risk){
    kind='warn';icon='triangle-alert'
    const n=r.totals[2]
    label=byProduct(`${n} resource${n===1?'':'s'} will be destroyed`,deletionLabel(n)+' in this preview',deletionLabel(n)+' in this change set')
    explanation=byProduct('Applying this plan would destroy '+r.ops[0].fields[1]+'.','Review the delete before requesting an update. Apply reruns Python and changes can differ.','Check the deletion policy for '+r.ops[0].fields[0]+'. The final retention behavior depends on that policy.')
  }else if(r.expired){kind='warn';icon='clock-3';label='Plan expired';explanation='This record is available for reference only.'}
  else if(!r.ops.length){kind='ok';icon='circle-check';label='No changes';explanation='The preview proposed no changes to this target.'}
  if(historicalCheck(r)){
    if(r.finding==='Clean'){kind='neutral';icon='history'}
    label+=' on '+formatDay(r.time)
  }
  const banner=label?`<div class="banner ${kind}">${ico(icon,20)}<div><h2>${label}</h2><p>${explanation}</p></div></div>`:''
  const intro=byProduct('Terraform compares the configuration with the refreshed state.','Pulumi compares this program with recorded state. Apply runs Python again without a saved plan. Changes can differ.','This plan created a change set for review. It did not update the stack.')
  const details=`<dl class="nativefacts">${coded('Folder',r.folder)}${cf?coded('Stack ARN',r.arn):pulumi?(r.failed||r.running?fact('Managed resources','Unavailable'):fact('Managed resources',r.managed)):fact('Engine','Terraform')}${r.drift&&product==='tf'?fact('Security and cost','Skipped for drift'):''}</dl>`
  const cfDrift=cf&&r.drift&&!r.failed?`<div class="stack"><h3>Stack drift status${historicalCheck(r)?' at check time':''}</h3><code>${r.finding==='Drifted'?'DRIFTED':'IN_SYNC'}</code><p>The hosted reply reports stack status only. Resource and property differences are unavailable.</p></div>`:''
  const body=r.ops.length?`<div class="summary"><h2>${r.drift?nativeOperation(r):byProduct('Resource changes','Preview operations','UPDATE change set')}</h2><div>${operationNames[product].map((op,n)=>`<span>${op} <b class="op o${n}">${r.totals[n]}</b></span>`).join('')}</div></div>
   <div class="operations">${r.ops.map(o=>operation(o,r)).join('')}</div>
   ${cf?`<p class="explanation">At plan time · AVAILABLE · ${formatDay(r.time+r.seconds*1000)}, ${clock(r.time+r.seconds*1000)} UTC · 0 replacements · 0 conditional replacements</p>`:pulumi?'<p class="explanation">Native totals may include bookkeeping. Public resource types are grouped. Resource names and values are withheld.</p>':r.drift?'':'<p class="explanation">These are proposed changes. A nonzero plan can be flagged as drift in the PR reply.</p>'}`:''
  return `<div class="evidence">${banner}${!r.drift&&r.ops.length&&!r.risk?`<p class="explanation">${intro}</p>`:''}${cfDrift}${body}${details}</div>`
}
function operation(o,r){
  const [id,addr,type,aws,line]=o.fields
  const title=byProduct(addr,type,id)
  const item=`<span class="opname o${o.index}">${ico(['plus','refresh-cw','minus'][o.index],14)}${o.verb}</span><code>${title}</code>`
  if(product==='pulumi')return `<div>${item}<span>× 1</span></div>`
  if(product==='cf')return `<div>${item}<code class="muted">${aws}</code></div>`
  return `<details ${o.index===2?'open':''}><summary>${item}${ico('chevron-down')}</summary><pre class="o${o.index}">${esc(line)}</pre></details>`
}
function openHelp(which){
  const r=current||rows[0],p=product
  const folder=r.folder
  const sections={
   keys:['Keyboard shortcuts',`<dl class="record keyslist">${[['Search','/'],['Move between runs','↑ ↓'],['Open focused item','Enter'],['Return to list or dismiss','Esc'],['Keyboard shortcuts','?']].map(([label,key])=>fact(label,`<kbd>${key}</kbd>`)).join('')}</dl>`],
   sample:['Offline sample',`<p>Runs, timelines, PRs and resource evidence are simulated as of December 29, 2026 at 13:30 UTC. No live data is loaded. Nothing is posted or executed.</p><p>Needs attention includes failures, risky or expired plans, detected drift and unknown findings. Drift shows the latest check per target, with earlier checks ordered from oldest to newest.</p><p>Execution describes whether the check ran successfully. Only an explicit finding can establish clean drift.</p>`],
   guide:['GitHub PR guide',`<p>Use a new comment for each step on the same open pull request. Only authorized collaborators can request changes. These examples stay offline.</p>
     <h3>Inspect the target</h3><code class="snippet">${p} plan ${folder}</code><code class="snippet">${p} drift ${p==='tf'?'pipeline '+r.slug:folder}</code>
     <p>${byProduct('On GitHub, Terraform drift requires a configured pipeline. A drift run cannot authorize apply. Apply uses the saved plan pinned to the commit.','Drift is a refresh preview only. Apply runs Python again without a saved plan. Actual changes can differ. Earlier tokens may still be valid.','Planning can write a change set. Review removals and replacements. Drift returns stack status only.')}</p>
     <h3>Apply after review</h3><p>Stop if the check failed or drift is unresolved. Verify the fresh plan, pinned commit, target, account and required approvals. Account and folder permissions must allow the change.</p>
     <b>1. Request an intent</b><code class="snippet">${p} apply ${folder}</code>
     <b>2. Confirm separately</b><p>Verify the bot’s pinned plan and commit. Use the issued token within 10 minutes in a separate PR comment.</p><code class="snippet">${p} apply confirm &lt;token&gt;</code>
     <details><summary>Destroy has separate gates ${ico('chevron-down')}</summary><p>Review a fresh destroy plan and confirm the exact target. Destroy requires its own permission, intent and separate confirmation.</p>${['plan --destroy '+folder,'destroy '+folder,'destroy confirm &lt;token&gt;'].map(s=>`<code class="snippet">${p} ${s}</code>`).join('')}</details>`]
  }
  const [title,body]=sections[which]
  dialog.innerHTML=`<div class="sectionhead"><h2 id="dialogTitle">${title}</h2>${action('close','x','Close','iconbtn')}</div><div class="help">${body}</div>`
  dialog.showModal()
  dialog.scrollTop=0
}

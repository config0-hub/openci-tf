// Deterministic examples. All relative times use the same frozen snapshot.
const products={tf:'Terraform',pulumi:'Pulumi',cf:'CloudFormation'}
const snapshot=Date.parse('2026-12-29T13:30:00Z')
const targets=[
  ['payments','prod','payments-infra','us-east-1','482','Retire the legacy queue','mia.chen'],
  ['edge','prod','networking','us-west-2','218','Update edge routing','alex.kim'],
  ['identity','staging','platform','us-east-1','631','Split worker permissions','noah.w'],
  ['checkout','prod','payments-infra','eu-west-1','479','Scale checkout workers','nina.patel'],
  ['observability','prod','platform','us-east-1','627','Extend log retention','sam.rivera'],
  ['orders','dev','commerce','eu-west-1','304','Add order notifications','leo.m'],
  ['network','staging','networking','us-west-2','216','Review subnet routes','sana.k'],
  ['billing','prod','payments-infra','us-east-1','476','Tune billing capacity','mia.chen'],
  ['catalog','dev','commerce','us-west-2','303','Sync search indexes','leo.m'],
  ['data-warehouse','prod','analytics','eu-west-1','172','Update export role','emily.park']
]
// logical ID, Terraform address, Pulumi type, CloudFormation type, plan text
const resources={
  LegacyQueue:['LegacyQueue','aws_sqs_queue.legacy','aws:sqs/queue:Queue','AWS::SQS::Queue','- name = "payments-legacy"'],
  WorkerQueue:['WorkerQueue','aws_sqs_queue.worker','aws:sqs/queue:Queue','AWS::SQS::Queue','~ visibility_timeout_seconds = 30 -> 90'],
  DeadLetterQueue:['DeadLetterQueue','aws_sqs_queue.dead_letter','aws:sqs/queue:Queue','AWS::SQS::Queue','+ message_retention_seconds = 1209600'],
  QueueAlarm:['QueueAlarm','aws_cloudwatch_metric_alarm.depth','aws:cloudwatch/metricAlarm:MetricAlarm','AWS::CloudWatch::Alarm','+ threshold = 1000'],
  EdgeRecord:['EdgeRecord','aws_route53_record.edge','aws:route53/record:Record','AWS::Route53::RecordSet','~ ttl = 60 -> 300'],
  EdgeCache:['EdgeCache','aws_cloudfront_distribution.edge','aws:cloudfront/distribution:Distribution','AWS::CloudFront::Distribution','~ price_class = "PriceClass_100" -> "PriceClass_200"'],
  CheckoutWorkers:['CheckoutWorkers','aws_ecs_service.checkout','aws:ecs/service:Service','AWS::ECS::Service','~ desired_count = 3 -> 6'],
  LogGroup:['ServiceLogGroup','aws_cloudwatch_log_group.service','aws:cloudwatch/logGroup:LogGroup','AWS::Logs::LogGroup','~ retention_in_days = 14 -> 60'],
  BillingTable:['BillingTable','aws_dynamodb_table.ledger','aws:dynamodb/table:Table','AWS::DynamoDB::Table','~ read_capacity = 10 -> 25'],
  OldPolicy:['LegacyAccess','aws_iam_policy.legacy','aws:iam/policy:Policy','AWS::IAM::ManagedPolicy','- name = "legacy-export"'],
  ExportRole:['ExportRole','aws_iam_role.export','aws:iam/role:Role','AWS::IAM::Role','+ name = "weekly-export"'],
  NetworkRoute:['PrivateRoute','aws_route.private','aws:ec2/route:Route','AWS::EC2::Route','~ nat_gateway_id = "nat-7fd42" -> "nat-e8401"'],
  IndexJob:['IndexJob','aws_lambda_function.index','aws:lambda/function:Function','AWS::Lambda::Function','~ timeout = 30 -> 60']
}
const diffs=['~WorkerQueue','~EdgeRecord ~EdgeCache','~LogGroup','~CheckoutWorkers','~LogGroup','~WorkerQueue','~NetworkRoute','~BillingTable','~IndexJob','~LogGroup']
const operationNames={
  tf:['Add','Change','Destroy'],pulumi:['Create','Update','Delete'],cf:['Add','Modify','Remove']
}
function hex(seed,length=8){
  let n=(seed+9)*127991
  let out=''
  while(out.length<length){
    n=(Math.imul(n,1664525)+1013904223)>>>0
    out+=n.toString(16).padStart(8,'0')
  }
  return out.slice(0,length)
}
const formatDay=t=>new Date(t).toLocaleDateString('en-US',{month:'short',day:'numeric',timeZone:'UTC'})
const clock=t=>new Date(t).toISOString().slice(11,19)
const duration=n=>[n>=60?Math.floor(n/60)+'m':'',n%60?n%60+'s':''].filter(Boolean).join(' ')
const ago=t=>{
  const m=Math.max(1,Math.round((snapshot-t)/60000))
  return m<60?m+' min ago':m<1440?Math.floor(m/60)+' hr ago':formatDay(t)+', '+clock(t).slice(0,5)
}
function records(p){
  const rows=[]
  function make(i,minutes,seconds,verb,value,pattern='',gen=0){
    const [name,env,project,region,prNum,title,actor]=targets[i]
    const folder='infra/'+name+'/'+env, repo='acme/'+project
    const slug=name+'-'+env
    const account={prod:'123456789012',staging:'210987654321',dev:'345678901234'}[env]
    const stack=p==='pulumi'?name+'/'+env:slug
    const target=p==='tf'?folder:stack
    const arn='arn:aws:cloudformation:'+region+':'+account+':stack/'+slug+'/'+[8,4,4,4,12].map((s,j)=>hex(i*52+j,s)).join('-')
    const seed=minutes*5+i+(p==='tf'?0:p==='cf'?123:231)
    const time=snapshot-minutes*60000, id=p==='tf'?time+'.'+hex(seed):hex(seed,64)
    const short=p==='tf'?id.split('.')[1]:id.slice(0,8)
    const drift=verb==='Drift',plan=verb==='Plan'
    const failed=value==='failed',running=value==='running'
    const execution=failed?'Failed':running?'In progress':'Completed'
    const finding=drift?(failed||value==='unknown'?'Unknown':value==='drifted'?'Drifted':'Clean'):''
    const ops=(drift&&p==='cf'?'':pattern).split(' ').filter(Boolean).map(token=>{
      const index='+~-'.indexOf(token[0])
      return {index,verb:operationNames[p][index],fields:resources[token.slice(1)]}
    })
    const totals=operationNames[p].map((_,n)=>ops.filter(o=>o.index===n).length)
    const risk=plan&&totals[2]>0
    const expired=plan&&minutes>1440
    const ref=gen>0?Number(prNum)-gen*6:prNum
    const headline=gen>0?['','Verify environment settings','Review infrastructure baseline','Check service configuration'][gen]:title
    const sha=hex((i+4)*373+gen*427,40)
    const command=p+' '+verb.toLowerCase()+' '+(drift&&p==='tf'?'pipeline '+slug:folder)
    rows.push({i,name,env,folder,repo,region,actor,pr:ref,title:headline,slug,account,stack,target,arn,id,short,
      time,seconds,verb,drift,plan,failed,running,execution,finding,ops,totals,risk,expired,sha,command,
      attention:failed||risk||['Drifted','Unknown'].includes(finding)||expired,managed:[9,12,5,16,8,4,22,7,10,13][i]})
  }
  make(0,3,92,'Plan','completed','-LegacyQueue ~WorkerQueue +DeadLetterQueue +QueueAlarm')
  make(3,4,240,'Plan','running')
  make(1,9,48,'Drift','drifted',diffs[1])
  make(2,16,22,'Plan','failed')
  make(4,24,68,'Plan','completed',diffs[4])
  make(5,37,56,'Drift','clean')
  make(6,48,32,'Drift','failed')
  make(7,64,89,'Plan','completed',diffs[7])
  make(8,89,45,'Plan','completed')
  make(9,126,121,'Plan','completed','-OldPolicy +ExportRole')
  make(5,161,60,'Plan','completed','+DeadLetterQueue')
  make(0,182,67,'Drift','clean')
  make(3,236,62,'Drift','drifted',diffs[3])
  make(4,275,75,'Drift','clean')
  make(7,300,43,'Drift',p==='tf'?'unknown':'failed')
  make(2,386,48,'Drift','clean')
  make(9,398,55,'Drift','clean')
  make(8,412,63,'Drift','drifted',diffs[8])
  make(1,510,71,'Plan','completed',diffs[1])
  make(3,645,65,'Plan','completed',diffs[3],1)
  make(6,3030,83,'Plan','completed',diffs[6],2)
  for(let g=1;g<=3;g++) targets.forEach((_,i)=>{
    const state=(i+g*2)%5===0?'drifted':(i*3+g)%13===0?'failed':'clean'
    make(i,1440*g+49*i+15*g,35+(32*i+5*g)%64,'Drift',state,state==='drifted'?diffs[i]:'',g)
  })
  return rows.sort((a,b)=>b.time-a.time)
}

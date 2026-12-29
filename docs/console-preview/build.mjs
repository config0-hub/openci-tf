import {readFileSync as read, writeFileSync as write} from 'node:fs'
import {fileURLToPath} from 'node:url'
process.chdir(fileURLToPath(new URL('.',import.meta.url)))
const source=p=>read(p,'utf8')
const sprite=Object.entries(JSON.parse(source('assets/icons.json'))).map(([key,[w,h,body]])=>`<symbol id="i-${key}" viewBox="0 0 ${w} ${h}">${body}</symbol>`).join('')
const mascots={tf:source('assets/owl.svg'),pulumi:source('assets/hummingbird.svg'),cf:source('assets/fox.svg')}
const licenses=['inter','jetbrains-mono','lucide'].map(k=>source(`assets/${k}-LICENSE`)).join('\n')
const font=k=>{
  const data=read(`assets/${k}.woff2`).toString('base64')
  // The thread preview scans raw HTML, including the bytes of embedded fonts.
  const encoded=data.replace(/v(?=h|b|i|min|max)/gi,c=>c==='v'?'%76':'%56')
  return `@font-face{font-family:${k};font-style:normal;font-weight:100 900;font-display:swap;src:url(data:font/woff2;base64,${encoded}) format('woff2')}`
}
const script=['data','components','map','detail','app'].map(k=>source('src/'+k+'.js')).join('\n')
const styles=source('src/style.css')+'\n'+source('src/map.css')
for (const variant of ['','tf','pulumi','cf','inline']) {
  const inline=variant==='inline', pin=inline?'':variant
  const name=inline?'inline.html':pin?'openci-'+pin+'.html':'index.html'
  const layout=inline
    ? '#preview{height:740px;position:relative;overflow:auto;scroll-padding-block:calc(var(--pinned,0px) + 12px) 12px;background:var(--canvas);--dialog-height:656px}'
    : ':root{scroll-padding-block:calc(var(--pinned,0px) + 12px) 12px;background:var(--canvas);--dialog-height:88%}'
  const html=`<!doctype html>
<html lang="en" data-theme="dark" data-product="${pin||'tf'}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; font-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'none'; object-src 'none'; form-action 'none'; base-uri 'none'">
<title>OpenCI</title>
<style>${font('inter')}${font('jetbrains-mono')}${styles}${layout}</style>
</head>
<body>
<svg xmlns="http://www.w3.org/2000/svg" style="position:absolute;width:0;height:0;overflow:hidden" aria-hidden="true"><defs>${sprite}</defs></svg>
${inline?'<div id="preview">':''}
<a href="#content" class="skip">Skip to content</a>
<header id="mast"></header>
<main id="content" tabindex="-1"></main>
<dialog aria-labelledby="dialogTitle"></dialog>
<div id="toast" role="status"></div>
<noscript>OpenCI needs JavaScript to browse these offline examples.</noscript>
${inline?'</div>':''}
<script>(()=>{'use strict';const PIN='${pin}';
const mascots=${JSON.stringify(mascots)};
${script}
})();</script>
<!-- Product marks from SVG Logos via Iconify, CC0. Trademarks belong to their owners.
${licenses.replaceAll('--','- -')} -->
</body></html>`
  if(/vh|vmin|vmax|\d(?:[sld]?vb)\b/i.test(html))throw Error('Unexpected viewport height unit in '+name)
  write(name,html)
  console.log(name,Buffer.byteLength(html),'bytes')
}

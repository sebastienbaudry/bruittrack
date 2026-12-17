// The continuous history is independent of the legacy event and spectrum requests.
const el = id => document.getElementById(id);
const monitor = {span:3600, end:null, data:null, index:-1, selected:null, request:0,
  sensors:[true,true], focus:null, log:null, page:'suivi', pending:false};
const numFR = (n, digits=2) => Number(n).toLocaleString('fr-FR',{maximumFractionDigits:digits});
const hr = t => formatDate(t).slice(0,8);
const dayFR = t => formatDate(t).slice(9);
const intervalLabel = (t,u) => (dayFR(t)===dayFR(u)?'':dayFR(t)+' · ')+hr(t)+' – '+hr(u)+' · '+dayFR(u);
const anyMatch = ch => ch && ch.beats.some(b=>b.envelope_hz!=null);
const parisDay = new Intl.DateTimeFormat('en-US',{timeZone:TZ_VIZ,weekday:'short'});
const isWeekend = t => ['Sat','Sun'].includes(parisDay.format(t*1000));
function unpackChannel([peaks,modulations,beats]) {
  return {
    peaks:peaks.map(([hz,dbfs,contrast_db])=>({hz,dbfs,contrast_db,near_mains:hz>=49 && hz<=51})),
    modulations:modulations.map(([center_hz,rate_hz,depth_pct])=>({center_hz,rate_hz,depth_pct,period_s:1/rate_hz})),
    beats:beats.map(([a,b,envelope_hz])=>({tones_hz:[a,b],delta_hz:b-a,envelope_hz}))
  };
}
function sensorCard(name, ch, inspect=false, historical=false) {
  const air = name==='air';
  const peaks = ch.peaks.map(p=>{
    const f=numFR(p.hz);
    const rise=p.rise_db?.[name];
    const label=inspect?'<button class="lineHz" title="Centrer le graphique sur cette raie" data-hz="'+p.hz+'">'+f+' Hz</button>':f+' Hz';
    return '<tr><td>'+label+(p.near_mains?' <span class="near" title="Proche du secteur">⚠ 50 Hz</span>':'')+'</td><td>'+p.dbfs+'</td><td>+'+p.contrast_db+'</td>'+(historical?'<td>'+(rise==null?'—':(rise>0?'+':'')+numFR(rise))+'</td>':'')+'</tr>';
  });
  const title='<div class="sensorTitle"><span class="sensorName '+(air?'air':'piezo')+'">'+(air?'Micro · air':'Piézo · structure')+'</span><small>'+peaks.length+' raie'+(peaks.length!==1?'s':'')+'</small></div>';
  if(!peaks.length) return '<article class="mpanel">'+title+'<p>Aucune raie retenue sur cette fenêtre.</p></article>';
  const pairs=ch.beats.filter(b=>b.envelope_hz!=null);
  const candidates=ch.beats.filter(b=>b.envelope_hz==null);
  const pairText=b=>b.tones_hz.map(f=>numFR(f)).join(' + ')+' Hz · écart '+numFR(b.delta_hz)+' Hz';
  const modList=ch.modulations.map(m=>'<div class="wave"><b>'+numFR(m.center_hz)+' Hz</b> · modulation à '+numFR(m.rate_hz)+' Hz · période '+numFR(m.period_s,3)+' s · profondeur '+m.depth_pct+' %</div>');
  const mods=modList.slice(0,2).join('')+(modList.length>2?'<details><summary>Autres modulations ('+(modList.length-2)+')</summary>'+modList.slice(2).join('')+'</details>':'');
  const hits=pairs.map(b=>'<div class="match"><b>Paire concordante</b> · '+pairText(b)+' · enveloppe '+numFR(b.envelope_hz)+' Hz</div>').join('');
  const others=candidates.length?'<details><summary>'+candidates.length+(candidates.length===1?' paire':' paires')+' sans modulation concordante</summary><div class="candidate">'+candidates.map(pairText).join('<br>')+'</div></details>':'';
  const table='<table class="peakTable"><thead><tr><th>Fréquence</th><th>Niveau<br>dBFS</th><th>Contraste<br>dB</th>'+(historical?'<th>Variation<br>dB</th>':'')+'</tr></thead><tbody>'+peaks.slice(0,5).join('')+'</tbody></table>';
  return '<article class="mpanel">'+title+hits+(mods||'<p>Aucune modulation retenue</p>')+table+
    (peaks.length>5?'<details><summary>Voir les '+(peaks.length-5)+' autres raies</summary>'+table.split('<tbody>')[0]+'<tbody>'+peaks.slice(5).join('')+'</tbody></table></details>':'')+others+'</article>';
}
function sensorsHtml(sensors,inspect=false,historical=false) {
  return ['air','structure'].map(name=>sensorCard(name,sensors[name],inspect,historical)).join('');
}
function updateHealth(d) {
  const age=d.latest==null?Infinity:d.now-d.latest-d.window;
  const fresh=d.enabled && age>=-5 && age<90;
  el('health').classList.toggle('good',fresh);
  el('health').textContent=!d.enabled?'Suivi désactivé':fresh?'Suivi actif · '+hr(d.latest+d.window):d.latest==null?'En attente de mesures':'Dernière mesure · '+formatDate(d.latest+d.window);
}
async function loadMonitor(force=false) {
  if(!force && monitor.pending) return;
  if(!force && monitor.end && monitor.end===monitor.data?.end && monitor.span===monitor.data.end-monitor.data.start) {
    updateOtherHealth();drawMonitor();return;
  }
  const serial=++monitor.request;
  monitor.pending=true;
  const url='/api/monitor?span='+monitor.span+(monitor.end?'&end='+monitor.end:'');
  try {
    const res=await fetch(url,{cache:'no-store'});
    if(!res.ok) throw Error(res.status);
    const d=await res.json();
    if(serial!==monitor.request) return;
    updateHealth(d);
    const rows=new Map();
    for(const [t,a,b] of d.samples) rows.set(t,{t,sensors:{air:unpackChannel(a),structure:unpackChannel(b)}});
    for(const [t,rpm,mask] of d.rotation) rows.set(t,{...rows.get(t),t,rpm:rpm/10,mask});
    d.rows=[...rows.values()].sort((a,b)=>a.t-b.t);
    monitor.data=d;
    el('mPeriod').textContent=intervalLabel(d.start,d.end)+' · Paris';
    el('mLive').setAttribute('aria-pressed',String(monitor.end===null));
    el('mNext').disabled=monitor.end===null;
    el('mMsg').hidden=!d.invalid;
    el('mMsg').textContent=d.invalid+' fenêtre(s) illisible(s)';
    const n=d.samples.length;
    const mod=d.rows.filter(r=>r.sensors && Object.values(r.sensors).some(ch=>ch.modulations.length)).length;
    const matched=d.rows.filter(r=>r.sensors && Object.values(r.sensors).some(anyMatch)).length;
    const rpm=d.rotation.filter(r=>r[1]>0).map(r=>r[1]/10);
    const count=Math.round((d.end-d.start)/d.window);
    const facts=[
      ['Fenêtres de 30 s',n+' <small>/ '+count+'</small>',d.logs.length+(d.logs.length>1?' gênes déclarées':' gêne déclarée'),'mint'],
      ['Avec modulation',mod+' <small>fenêtres</small>',n?numFR(100*mod/n,1)+' % des mesures':'Aucune mesure','ice'],
      ['Paires concordantes',matched+' <small>fenêtres</small>','Écart et modulation proches','gold'],
      ['Rotation équivalente',rpm.length?numFR(Math.min(...rpm))+(Math.max(...rpm)!==Math.min(...rpm)?' – '+numFR(Math.max(...rpm)):'')+' <small>tr/min</small>':'—',d.rpm_enabled?rpm.length+' détections · '+d.regimes.length+' régimes':'Suivi désactivé','violet']
    ];
    el('mFacts').innerHTML=facts.map(([k,v,sub,color])=>'<article style="--tint:var(--'+color+')"><span>'+k+'</span><strong>'+v+'</strong><small>'+sub+'</small></article>').join('');
    el('mRegimes').innerHTML=d.regimes.length?'<table><thead><tr><th>Début</th><th>Fin observée</th><th>tr/min</th><th>Deux capteurs</th><th>Transition</th></tr></thead><tbody>'+d.regimes.map(([t,u,r,c,b,reason])=>'<tr><td>'+hr(t)+'</td><td>'+hr(u)+'</td><td>'+numFR(r)+'</td><td>'+b+' / '+c+'</td><td>'+escapeLabel(reason)+'</td></tr>').join('')+'</tbody></table><p>Régimes observés dans la période affichée uniquement. La détection repose sur une famille d’harmoniques.</p>':'<p>Aucun régime confirmé pendant cette période.</p>';
    const index=d.rows.findIndex(row=>row.t===monitor.selected);
    selectMeasure(index>=0?index:d.rows.length-1,monitor.selected!=null && index>=0);
  } catch(e) {
    if(serial!==monitor.request) return;
    el('mMsg').hidden=false;
    el('mMsg').textContent='Suivi indisponible. '+(monitor.data?'Les dernières données chargées restent affichées. ':'')+'Utilise Actualiser pour réessayer.';
    el('health').textContent='État inconnu';
    el('health').classList.remove('good');
  } finally {if(serial===monitor.request) monitor.pending=false;}
}
function selectMeasure(i,pin=true) {
  const d=monitor.data;
  if(!d)return;
  const row=d.rows[i];
  monitor.index=i;
  monitor.selected=pin && row?row.t:null;
  if(monitor.selected!=null && !monitor.end) {
    monitor.end=d.end;
    el('mLive').setAttribute('aria-pressed','false');
    el('mNext').disabled=false;
  }
  el('mRange').max=Math.max(0,d.rows.length-1);
  el('mRange').value=Math.max(0,i);
  el('mRange').disabled=d.rows.length<2;
  el('mBack').disabled=i<=0;
  el('mFwd').disabled=i>=d.rows.length-1;
  el('mLatest').disabled=!row || (monitor.selected==null && !monitor.end);
  el('mZoom').disabled=!row;
  el('mEmpty').hidden=!!row;
  el('mEmpty').textContent='Aucune mesure disponible sur cette période. Le journal conserve les anciens extraits.';
  const mask=['','micro','piézo','deux capteurs'];
  const rpm=row?.rpm?numFR(row.rpm)+' tr/min · '+mask[row.mask]:row?.rpm===0?'Rotation non détectée':'Rotation non mesurée';
  el('mSelected').innerHTML=row?hr(row.t)+' – '+hr(row.t+d.window)+' <small> · '+rpm+'</small>':'Détail des capteurs';
  el('mDetail').innerHTML=row?.sensors?sensorsHtml(row.sensors,true):row?'<p>Rotation uniquement · pas de mesure spectrale.</p>':'';
  drawMonitor();
}
function monitorBounds() {
  const center=monitor.focus??39;
  const bands={all:[MIN_EVENT_HZ,FREQ_MAX],low:[MIN_EVENT_HZ,35],mid:[35,70],high:[70,FREQ_MAX],custom:[center-2,center+2]};
  const [a,b]=bands[el('mBand').value];
  return [Math.max(a,MIN_EVENT_HZ),Math.min(b,FREQ_MAX)];
}
function drawMonitor(){
  const d=monitor.data;
  if(!d || monitor.page!=='suivi')return;
  showPresence(d);
  el('mTip').hidden=true;
  const canvas=el('mPlot'),ctx=canvas.getContext('2d'),w=canvas.clientWidth,h=canvas.clientHeight;
  if(!w)return;
  const ratio=Math.min(2,window.devicePixelRatio||1);
  canvas.width=w*ratio;canvas.height=h*ratio;ctx.scale(ratio,ratio);
  const l=56,right=w-12,top=11,base=h-86,span=d.end-d.start,unit=(right-l)/span;
  const x=t=>l+(t-d.start)*unit;
  const [lo,hi]=monitorBounds();
  const y=f=>base-(f-lo)/(hi-lo)*(base-top);
  const label=(s,a,b,align='right',color='#a7bacc')=>{ctx.fillStyle=color;ctx.textAlign=align;ctx.fillText(s,a,b)};
  ctx.font='11px Segoe UI, sans-serif';
  ctx.fillStyle='#0c1521';ctx.fillRect(l,top,right-l,base-top+60);
  const ticks=w<480?3:6;
  for(let i=0;i<=ticks;i++){
    const t=d.start+span*i/ticks;
    ctx.fillStyle='#243246';ctx.fillRect(x(t),top,1,base-top+60);
    label(hr(t).slice(0,5),x(t),h-6,i===0?'left':i===ticks?'right':'center');
  }
  for(let i=0;i<=4;i++){
    const f=lo+(hi-lo)*i/4;
    label(numFR(f,2),l-9,y(f)+4);
    ctx.fillStyle='#233045';ctx.fillRect(l,y(f),right-l,1);
  }
  label('Modul.',l-9,base+22);
  label('tr/min',l-9,base+49);
  ctx.save();ctx.beginPath();ctx.rect(l,top-3,right-l,base-top+64);ctx.clip();
  const gap=(a,b)=>{
    if(b-a<3)return;
    const width=x(b)-x(a);
    ctx.save();ctx.beginPath();ctx.rect(x(a),top,width,base-top+26);ctx.clip();
    ctx.strokeStyle='#344256';ctx.beginPath();
    for(let i=x(a);i<x(b)+base;i+=7){ctx.moveTo(i,top);ctx.lineTo(i-base,base+26)}
    ctx.stroke();ctx.restore();
  };
  let prev=d.start;
  const rpm=d.rotation.map(r=>r[1]/10).filter(Boolean);
  const min=Math.min(...rpm),max=Math.max(...rpm);
  for(const row of d.rows){
    const a=x(row.t),width=Math.max(1,unit*d.window);
    if(row.sensors){
      gap(prev,row.t);prev=row.t+d.window;
      Object.values(row.sensors).forEach((ch,j)=>{
        if(!monitor.sensors[j])return;
        ctx.fillStyle=j?'#bb9cff':'#52e0c3';
        for(const p of ch.peaks){
          if(p.hz<lo||p.hz>hi)continue;
          ctx.globalAlpha=Math.min(1,.38+p.contrast_db/48);
          ctx.fillRect(a,y(p.hz)+(j?0:-2),width,2);
        }
        ctx.globalAlpha=1;
        if(ch.modulations.length){
          ctx.fillStyle=anyMatch(ch)?'#ffbf65':'#7ac8ff';
          ctx.fillRect(a,base+11+j*8,Math.max(1,width-.7),7);
        }
      });
    }
    if(row.rpm){
      ctx.fillStyle='#bb9cff';
      ctx.fillRect(a,base+52-16*(row.rpm-min)/Math.max(1,max-min),width,3);
    }
  }
  gap(prev,d.end);
  ctx.fillStyle='#ff8e96';
  for(const [,t] of d.logs){ctx.fillRect(x(t),top,2,base-top);ctx.fillRect(x(t)-2,top-2,6,6)}
  const row=d.rows[monitor.index];
  if(row){
    ctx.fillStyle='#ffffff18';ctx.fillRect(x(row.t),top,unit*d.window,base-top+60);
    ctx.fillStyle='#fff';ctx.fillRect(Math.min(right-2,x(row.t+15)),top,1.5,base-top+60);
  }
  ctx.restore();
}


function switchPage(page) {
  monitor.page=page;
  for(const button of el('views').children) {
    if(button.dataset.view===page) button.setAttribute('aria-current','page');
    else button.removeAttribute('aria-current');
  }
  el('suivi').hidden=page!=='suivi';
  el('journal').hidden=page!=='journal';
  el('spectres').hidden=el('eventPanels').hidden=page!=='spectres';
  if(page==='spectres') fitCanvas();
  if(page==='suivi')drawMonitor();
  else if(monitor.pending){monitor.request++;monitor.pending=false;}
  if(page!=='spectres') el('bannerAudioPlayer')?.pause();
  window.scrollTo(0,0);
  refreshAll();
}
function navigate(page){
  if(location.hash!=='#'+page)location.hash=page;
  else switchPage(page);
}
function visitHash(){
  const page=location.hash.slice(1);
  switchPage(['journal','spectres'].includes(page)?page:'suivi');
}
window.addEventListener('hashchange',visitHash);
el('views').onclick=e=>{if(e.target.dataset.view)navigate(e.target.dataset.view)};
function shiftMonitor(end) {
  monitor.end=end && end<(monitor.data?.now??Date.now()/1000)?Math.floor(end):null;
  monitor.selected=null;
  loadMonitor(true);
}
el('mDur').onclick=e=>{
  if(!e.target.dataset.span)return;
  monitor.span=Number(e.target.dataset.span);
  for(const button of el('mDur').children)button.setAttribute('aria-pressed',String(button===e.target));
  shiftMonitor(monitor.end);
};
el('mPrev').onclick=()=>{if(monitor.data)shiftMonitor(monitor.data.start)};
el('mNext').onclick=()=>{if(monitor.data)shiftMonitor(monitor.data.end+monitor.span)};
el('mLive').onclick=el('mLatest').onclick=()=>shiftMonitor(null);
el('mPick').onclick=()=>{
  el('mDate').hidden=!el('mDate').hidden;
  const t=monitor.data?.end??Date.now()/1000;
  el('mUntil').value=dayFR(t).split('/').reverse().join('-')+'T'+hr(t).slice(0,5);
  if(!el('mDate').hidden)el('mUntil').focus();
};
el('mUntil').oninput=e=>e.target.setCustomValidity('');
el('mDate').onsubmit=e=>{
  e.preventDefault();
  const field=el('mUntil');
  const stamp=Date.parse(field.value+'Z')/1000;
  const paris=[stamp-3600,stamp-7200].find(t=>dayFR(t).split('/').reverse().join('-')+'T'+hr(t).slice(0,5)===field.value);
  if(!paris || paris>Date.now()/1000 || paris<monitor.span){
    field.setCustomValidity('Choisis une heure passée et valide à Paris.');field.reportValidity();return;
  }
  el('mDate').hidden=true;shiftMonitor(paris);
};
el('mHz').min=MIN_EVENT_HZ;el('mHz').max=FREQ_MAX;
for(const opt of el('mBand').options) {
  if(opt.value==='high'&&FREQ_MAX<=70 || opt.value==='mid'&&(FREQ_MAX<=35||MIN_EVENT_HZ>=70) || opt.value==='low'&&MIN_EVENT_HZ>=35)opt.disabled=true;
}
function centerOn(value){
  monitor.focus=value;
  el('mHz').value=value;el('mBand').value='custom';
  el('mCustom').hidden=false;drawMonitor();
}
el('mBand').onchange=e=>{
  el('mCustom').hidden=e.target.value!=='custom';
  if(!el('mCustom').hidden){centerOn(Math.max(MIN_EVENT_HZ,Math.min(FREQ_MAX,+el('mHz').value)));el('mHz').select()}
  drawMonitor();
};
el('mCustom').onsubmit=e=>{e.preventDefault();centerOn(Number(el('mHz').value))};
el('mDetail').onclick=e=>{if(e.target.dataset.hz){centerOn(Number(e.target.dataset.hz));el('mPlot').scrollIntoView({block:'center'})}};
['mAir','mPiezo'].forEach((id,j)=>el(id).onclick=()=>{
  monitor.sensors[j]=!monitor.sensors[j];
  if(!monitor.sensors.some(Boolean))monitor.sensors[1-j]=true;
  ['mAir','mPiezo'].forEach((name,k)=>el(name).setAttribute('aria-pressed',String(monitor.sensors[k])));
  drawMonitor();
});
el('mRange').oninput=e=>selectMeasure(+e.target.value);
el('mBack').onclick=()=>selectMeasure(monitor.index-1);
el('mFwd').onclick=()=>selectMeasure(monitor.index+1);
function locateMeasure(e) {
  const d=monitor.data;
  if(!d?.rows.length)return null;
  const w=el('mPlot').clientWidth,h=el('mPlot').clientHeight;
  const t=d.start+(e.offsetX-56)/(w-68)*(d.end-d.start);
  if(t<d.start || t>=d.end)return null;
  const i=d.rows.findIndex(row=>row.t<=t && t<row.t+d.window);
  const row=d.rows[i];
  if(!row)return {text:hr(t)+' · Sans mesure',i};
  const text=[hr(row.t)+' – '+hr(row.t+d.window)];
  const [lo,hi]=monitorBounds();
  const hz=hi-(hi-lo)*(e.offsetY-11)/(h-97);
  if(e.offsetY>=h-57){
    text.push(row.rpm?numFR(row.rpm)+' tr/min':'Aucune rotation détectée');
  } else if(!row.sensors)text.push('Sans mesure spectrale');
  else Object.values(row.sensors).forEach((ch,j)=>{
    if(!monitor.sensors[j])return;
    const label=j?'Piézo':'Micro';
    if(e.offsetY>h-80){
      if(ch.modulations.length)text.push(label+' · '+ch.modulations.map(m=>numFR(m.center_hz)+' Hz / '+numFR(m.period_s)+' s').slice(0,3).join(' · '));
    }else{
      const p=ch.peaks.filter(p=>p.hz>=lo&&p.hz<=hi).sort((a,b)=>Math.abs(a.hz-hz)-Math.abs(b.hz-hz))[0];
      if(p && Math.abs(p.hz-hz)<(hi-lo)*12/(h-97))text.push(label+' · '+numFR(p.hz)+' Hz · '+p.dbfs+' dBFS');
    }
  });
  for(const [id,ts,level] of d.logs)if(ts>=row.t&&ts<row.t+d.window)text.push('Gêne n° '+id+' · '+level+'/5');
  return {i,text:text.join('\n')};
}
function showMonitorTip(e,point) {
  const tip=el('mTip');
  tip.hidden=!point;
  if(!point)return;
  tip.textContent=point.text;
  tip.style.left=Math.max(0,Math.min(e.offsetX+12,el('mPlot').clientWidth-tip.offsetWidth))+'px';
  tip.style.top=Math.max(0,e.offsetY-tip.offsetHeight-12)+'px';
}
el('mPlot').onpointermove=e=>{if(e.pointerType==='mouse')showMonitorTip(e,locateMeasure(e))};
el('mPlot').onpointerleave=()=>el('mTip').hidden=true;
el('mPlot').onclick=e=>{
  const point=locateMeasure(e);
  if(point?.i>=0)selectMeasure(point.i);
  showMonitorTip(e,point);
};
function showPresence(d) {
  el('mWatch').hidden=el('mBand').value!=='custom';
  if(el('mWatch').hidden)return;
  const target=monitor.focus;
  const n=d.samples.length;
  const results=['air','structure'].map((name,j)=>{
    const count=d.rows.filter(row=>row.sensors?.[name].peaks.some(p=>Math.abs(p.hz-target)<=.100001)).length;
    return (j?'Piézo ':'Micro ')+count+'/'+n+(n?' ('+numFR(100*count/n,1)+' %)':'');
  });
  el('mPresence').textContent='Présence à '+numFR(target)+' Hz ± 0,10 Hz · '+results.join(' · ');
}
function updateOtherHealth(){
  fetch('/api/monitor?span=60').then(res=>res.json()).then(updateHealth).catch(()=>{
    el('health').textContent='État inconnu';el('health').classList.remove('good');
  });
}

el('mZoom').onclick=()=>{
  const row=monitor.data?.rows[monitor.index];if(!row)return;
  if(selectedDiscomfort)closeDiscomfortBanner();
  tlMode={minT:row.t+15-300,span:600};tlScale={...tlMode};
  const [fLo,fHi]=monitorBounds();
  freqView={fLo,fHi};syncTlButtons();syncFreqButtons();
  navigate('spectres');
};
window.addEventListener('resize',drawMonitor);
function matchingLogs(){
  const period=el('jPeriod').value,filter=el('jSignal').value;
  const text=el('jSearch').value.toLocaleLowerCase('fr').trim();
  return discomfortLogs.filter(r=>{
    const hz=el('jHz').valueAsNumber;
    if(Number.isFinite(hz) && !Object.values(r.sensors||{}).some(c=>c.peaks.some(p=>Math.abs(p.hz-hz)<=.100001)))return false;
    if(text.startsWith('#') && text!=='#'+r.id)return false;
    if(period!=='all' && isWeekend(r.t0)!==(period==='we'))return false;
    if(el('jLevel').value && r.level!==Number(el('jLevel').value))return false;
    const match=Object.values(r.sensors||{}).some(anyMatch);
    if(filter==='beats'&&!match || filter==='mod'&&!r.mod_period_s ||
       filter==='none'&&(!r.complete || r.mod_period_s) || filter==='near'&&!r.near_mains)return false;
    return !text || text==='#'+r.id || (r.id+' '+formatDate(r.t0)+' '+(r.note||'')).toLocaleLowerCase('fr').includes(text);
  });
}
function inspectLog(id) {
  const d=discomfortLogs.find(r=>r.id===id);
  if(!d?.sensors?.air)return;
  monitor.log=id;
  const box=el('journalDetails');
  box.hidden=false;
  box.innerHTML='<div class="mbar"><h3>Gêne n° '+id+' · '+formatDate(d.t0)+'</h3><button onclick="closeLog()">Fermer ×</button></div>'+
    '<p>'+escapeLabel(sensorRise(d))+'</p><p>Variation par rapport à la même bande entre 65 et 5 minutes avant la déclaration. ⚠ Les raies proches de 50 Hz peuvent être liées au secteur.</p>'+
    '<div class="sensorGrid">'+sensorsHtml(d.sensors,false,true)+'</div>';
  box.scrollIntoView({block:'start'});
}
function closeLog(){monitor.log=null;el('journalDetails').hidden=true;}
for(const id of ['jPeriod','jSignal','jSearch','jHz','jLevel'])el(id).oninput=()=>{closeLog();renderDiscomfortTable()};
el('jReset').onclick=()=>{
  for(const id of ['jPeriod','jSignal','jLevel'])el(id).selectedIndex=0;
  el('jHz').value='';el('jSearch').value='';closeLog();renderDiscomfortTable();
};
el('findLogs').onclick=()=>{
  el('jReset').click();
  el('jHz').value=monitor.focus;
  renderDiscomfortTable();navigate('journal');
};
if(!IS_LOCAL)document.body.classList.add('reader');
initAutoRefresh();visitHash();

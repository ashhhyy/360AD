(() => {
  'use strict';
  const panel=document.getElementById('monthly-trend');
  if(!panel) return;
  const svg=document.getElementById('trend-chart');
  const initial=JSON.parse(document.getElementById('monthly-trend-data').textContent);
  const year=document.getElementById('trend-year'), mode=document.getElementById('trend-mode');
  const status=document.getElementById('trend-live'), detail=document.getElementById('trend-point-detail');
  // The server sends exact decimal strings. Display them without floating-point rounding.
  const money={format(value){
    const raw=String(value),match=raw.match(/^(-?)(\d+)(?:\.(\d{1,2}))?$/);
    if(!match)return '—';
    const [,sign,whole,fraction='']=match;
    return sign+'₱'+whole.replace(/\B(?=(\d{3})+(?!\d))/g,',')+'.'+fraction.padEnd(2,'0');
  }};
  const compact=new Intl.NumberFormat('en-PH',{notation:'compact',maximumFractionDigits:1});
  const NS='http://www.w3.org/2000/svg';
  let requestVersion=0, activeData=initial;
  function node(name,attrs,text){
    const n=document.createElementNS(NS,name);
    for(const [k,v] of Object.entries(attrs)) n.setAttribute(k,String(v));
    if(text!==undefined)n.textContent=text;
    svg.append(n); return n;
  }
  function set(id,value){document.getElementById(id).textContent=value;}
  function explain(row,data){
    detail.textContent=`${row.month} ${data.year} · Sales: ${money.format(row.sales)} · Project cost: ${money.format(row.cost)} · ${row.count} record${row.count===1?'':'s'}`;
  }
  function chart(data) {
    activeData=data;
    const delivered=data.mode==='delivered';
    set('trend-description',delivered?'Delivered job orders by delivery date. Actual job costs posted to stock and expenses.':'Accepted quotations by quotation date. Estimated cost from saved quotations; not cash received.');
    set('trend-sales-label',delivered?'Delivered sales (ex-VAT)':'Accepted sales (ex-VAT)');
    set('trend-cost-label',delivered?'Actual job cost':'Estimated project cost');
    set('trend-profit-label',delivered?'Gross profit':'Estimated gross profit');
    set('trend-total-sales',money.format(data.total_sales));set('trend-total-cost',money.format(data.total_cost));set('trend-total-profit',money.format(data.profit));document.getElementById('trend-total-profit').classList.toggle('ops-risk',Number(data.profit)<0);
    set('trend-project-count',`${data.count} record${data.count===1?'':'s'}`);
    status.textContent=`Updated ${data.updated} · auto-refresh every minute`;
    detail.textContent=data.count?'Hover or select a month to see its exact values. Future months without records are not plotted.':'No matching records for this year and view yet.';
    const table=document.getElementById('trend-table');
    table.replaceChildren(...data.months.map(row=>{
      const tr=document.createElement('tr');
      for(const value of [row.month,row.future?'—':money.format(row.sales),row.future?'—':money.format(row.cost),row.future?'—':String(row.count)]){
        const td=document.createElement('td');td.textContent=value;tr.append(td);
      }
      return tr;
    }));
    svg.replaceChildren();
    const w=900,h=300,left=80,right=25,top=18,bottom=44;
    const values=data.months.filter(m=>!m.future).flatMap(m=>[Number(m.sales),Number(m.cost)]);
    let max=Math.max(0,...values),min=Math.min(0,...values);
    const magnitude=Math.max(max-min,1);
    const base=Math.pow(10,Math.floor(Math.log10(magnitude/4)));
    const rough=magnitude/(4*base);
    const step=(rough<=1?1:rough<=2?2:rough<=5?5:10)*base;
    max=Math.max(step,Math.ceil(max/step)*step);
    min=Math.floor(min/step)*step;
    const x=i=>left+(w-left-right)*i/11;
    const y=v=>top+(max-v)*(h-top-bottom)/(max-min);
    for(let tick=min;tick<=max+step/1000;tick+=step){
      node('line',{x1:left,y1:y(tick),x2:w-right,y2:y(tick),stroke:Math.abs(tick)<step/1000?'#c8c0b5':'#eee9e3','stroke-width':1});
      node('text',{x:left-10,y:y(tick)+4,'text-anchor':'end',fill:'#746e65','font-size':12},'₱'+compact.format(tick));
    }
    data.months.forEach((row,i)=>{
      node('text',{x:x(i),y:h-15,'text-anchor':'middle',fill:row.future?'#b2aaa0':'#746e65','font-size':12},row.month);
    });
    const draw=(key,color,dash)=>{
      let path='',started=false;
      data.months.forEach((row,i)=>{
        if(row.future){started=false;return;}
        path+=`${started?' L':'M'} ${x(i)} ${y(Number(row[key]))}`;started=true;
      });
      if(path)node('path',{d:path,fill:'none',stroke:color,'stroke-width':3,'stroke-linejoin':'round','stroke-linecap':'round',...(dash?{'stroke-dasharray':'7 4'}:{})});
      data.months.forEach((row,i)=>{
        if(row.future)return;
        const c=node('circle',{cx:x(i),cy:y(Number(row[key])),r:4.1,fill:color,stroke:'#fff','stroke-width':1.5});
        const title=document.createElementNS(NS,'title');title.textContent=`${row.month}: ${money.format(row[key])}`;c.append(title);
      });
    };
    draw('sales','#18704a',false);draw('cost','#d97800',true);
    data.months.forEach((row,i)=>{
      if(row.future)return;
      const hit=node('rect',{x:x(i)-25,y:top,width:50,height:h-top-bottom,fill:'transparent',tabindex:0,role:'button','aria-label':`${row.month} sales ${money.format(row.sales)} cost ${money.format(row.cost)}`});
      hit.addEventListener('mouseenter',()=>explain(row,data));hit.addEventListener('focus',()=>explain(row,data));hit.addEventListener('click',()=>explain(row,data));
      hit.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();explain(row,data);}});
    });
  }
  async function refresh(manual=false){
    if(document.hidden&&!manual)return;
    const version=++requestVersion;
    const url=new URL(panel.dataset.trendUrl,window.location.href);
    url.searchParams.set('year',year.value);url.searchParams.set('mode',mode.value);
    if(manual)status.textContent='Refreshing monthly totals…';
    try{
      const response=await fetch(url,{cache:'no-store',credentials:'same-origin',headers:{Accept:'application/json'}});
      if(!response.ok||response.redirected)throw new Error('Refresh unsuccessful');
      const next=await response.json();
      if(version!==requestVersion)return;
      chart(next);
    }catch(err){
      if(version===requestVersion){
        status.textContent='Could not refresh. Showing the last successful totals.';
        year.value=String(activeData.year); mode.value=activeData.mode;
      }
    }
  }
  chart(initial);
  year.addEventListener('change',()=>refresh(true));mode.addEventListener('change',()=>refresh(true));
  document.getElementById('trend-refresh').addEventListener('click',()=>refresh(true));
  window.setInterval(()=>refresh(),60000);
})();

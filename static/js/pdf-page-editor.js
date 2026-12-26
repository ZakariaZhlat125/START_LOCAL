(()=>{"use strict";
const root=document.getElementById("sa-pdf-editor");if(!root)return;
const $=id=>document.getElementById(id);
const count=Number(root.dataset.count);
const original=Array.from({length:count},(_,i)=>({page:i+1,rotation:0}));
const clone=x=>x.map(p=>({...p}));
let pages=clone(original),active=1,history=[],saving=false,visible=false,loadedUrl="";
const changed=()=>JSON.stringify(pages)!==JSON.stringify(original);
const remember=()=>{history.push({pages:clone(pages),active});if(history.length>100)history.shift()};
const pos=()=>pages.findIndex(x=>x.page===active);
const disable=(id,v)=>{$(id).disabled=v;};
function render(){
  let idx=pos();if(idx<0){active=pages[0].page;idx=0;}
  const p=pages[idx];
  $("sa-page-count").textContent=pages.length+" / "+count;
  $("sa-page-label").textContent="الصفحة "+(idx+1)+" من "+pages.length+" · رقمها قبل التعديل "+active;
  const list=document.createDocumentFragment();
  for(const [i,item] of pages.entries()){
    const li=document.createElement("li"), btn=document.createElement("button");btn.type="button";
    btn.setAttribute("aria-current",String(item.page===active));
    btn.textContent="صفحة "+(i+1)+(item.page!==i+1?" (أصل "+item.page+")":"")+(item.rotation?" · "+item.rotation+"°":"");
    btn.addEventListener("click",()=>{active=item.page;render()});
    li.append(btn);list.append(li);
  }
  $("sa-pages").replaceChildren(list);
  disable("sa-prev",idx===0);disable("sa-next",idx===pages.length-1);
  disable("sa-move-prev",idx===0);disable("sa-move-next",idx===pages.length-1);
  disable("sa-remove",pages.length===1||!visible);
  disable("sa-undo",history.length===0);
  disable("sa-reset",!changed());disable("sa-save",!changed()||saving);
  $("sa-change-status").textContent="الصفحات المحذوفة: "+(count-pages.length)+(changed()?" · تغييرات غير محفوظة":" · لا توجد تغييرات");
  const path=root.dataset.pageUrl.replace(/\/1\/$/,"/"+p.page+"/");
  const url=new URL(path,location.origin);url.searchParams.set("v",root.dataset.version);url.searchParams.set("rotation",p.rotation);
  if(url.href!==loadedUrl){
    loadedUrl=url.href;visible=false;disable("sa-remove",true);
    $("sa-preview-status").textContent="جاري تحميل المعاينة…";
    const image=$("sa-page-image");image.hidden=true;
    image.onload=()=>{visible=true;image.hidden=false;disable("sa-remove",pages.length===1);$("sa-preview-status").textContent="";};
    image.onerror=()=>{visible=false;image.hidden=true;disable("sa-remove",true);$("sa-preview-status").textContent="لم تُحمّل الصفحة. أعد فتح المحرر إذا تغير الملف.";};
    image.src=url.href;
  }
}
function rotate(delta){remember();pages[pos()].rotation=(pages[pos()].rotation+delta+360)%360;render();}
function move(delta){const i=pos(),j=i+delta;if(j<0||j>=pages.length)return;remember();[pages[i],pages[j]]=[pages[j],pages[i]];render();}
$("sa-prev").onclick=()=>{const i=pos();if(i>0){active=pages[i-1].page;render();}};
$("sa-next").onclick=()=>{const i=pos();if(i<pages.length-1){active=pages[i+1].page;render();}};
$("sa-rotate-left").onclick=()=>rotate(-90);
$("sa-rotate-right").onclick=()=>rotate(90);
$("sa-move-prev").onclick=()=>move(-1);
$("sa-move-next").onclick=()=>move(1);
$("sa-remove").onclick=()=>{if(pages.length<=1||!visible)return;let i=pos();if(!confirm("حذف الصفحة المعروضة من النسخة المعدلة؟"))return;remember();pages.splice(i,1);active=pages[Math.min(i,pages.length-1)].page;render();};
$("sa-undo").onclick=()=>{const last=history.pop();if(last){pages=last.pages;active=last.active;render();}};
$("sa-reset").onclick=()=>{if(confirm("التراجع عن كل التعديلات غير المحفوظة؟")){pages=clone(original);active=1;history=[];render();}};
$("sa-save-form").onsubmit=e=>{if(saving||!changed()||!confirm("حفظ نسخة PDF معدلة؟ العدد الجديد "+pages.length+" صفحة. ستبقى النسخة السابقة محفوظة.")){e.preventDefault();return;}saving=true;$("sa-plan").value=JSON.stringify(pages);disable("sa-save",true);};
const restore=$("sa-restore-form");if(restore)restore.onsubmit=e=>{if(saving||!confirm("استعادة PDF السابق وإلغاء التعديلات الحالية غير المحفوظة؟")){e.preventDefault();return;}saving=true;};
window.addEventListener("beforeunload",e=>{if(changed()&&!saving){e.preventDefault();e.returnValue="";}});
render();
})();

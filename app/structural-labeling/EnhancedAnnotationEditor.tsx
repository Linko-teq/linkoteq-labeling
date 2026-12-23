"use client";
import {useEffect,useRef,useState} from "react";
import type {PointerEvent as PE,WheelEvent as WE} from "react";
import {applyAffine,rasterBBoxToSourcePage,validateRoundTrip} from "../../lib/structural-labeling/coordinates";
import {LABEL_CLASSES,bboxFromOrientedBBox,normalizeRotationDeg,type Annotation,type LabelClass,type OrientedBBox,type PdfPointBBox,type Point2D,type TransformMetadata,validateOrientedBBox} from "../../lib/structural-labeling/contract";
import {assertAnnotationsValid} from "../../lib/structural-labeling/validation";
import {labelingApi} from "./client";
import PrivateSourceCanvas from "./PrivateSourceCanvas";
import RotatedAnnotationOverlay from "./RotatedAnnotationOverlay";

type C={id:string;page_index:number|null;workflow_state:string;transform_metadata:unknown};
type R={annotations:Annotation[];transform_metadata:TransformMetadata;revision_no:number;revision_kind:string};
type Tool="draw"|"select"|"pan";
type EditGesture={kind:"move"|"resize";pointerId:number;start:Point2D;base:Annotation[];ids:string[];annotationId?:string;corner?:number};
const clone=(a:Annotation[])=>a.map(x=>({...x,bbox:{...x.bbox},oriented_bbox:x.oriented_bbox?{...x.oriented_bbox}:undefined,flags:{...x.flags}}));
function valid(v:unknown):v is TransformMetadata{
 if(!v||typeof v!=="object")return false;const x=v as Partial<TransformMetadata>;
 return x.coordinate_space==="source-page"&&x.unit==="pdf-point"&&x.transform_validation_state==="validated"&&typeof x.raster_width_px==="number"&&typeof x.raster_height_px==="number"&&typeof x.effective_page_width_pt==="number"&&typeof x.effective_page_height_pt==="number"&&Array.isArray(x.source_page_to_raster_affine)&&Array.isArray(x.raster_to_source_page_affine)
}
function obb(a:Annotation):OrientedBBox{return a.oriented_bbox??{center_x:(a.bbox.xmin+a.bbox.xmax)/2,center_y:(a.bbox.ymin+a.bbox.ymax)/2,width:a.bbox.xmax-a.bbox.xmin,height:a.bbox.ymax-a.bbox.ymin,rotation_deg:0}}

export default function EnhancedAnnotationEditor({candidate,revisions,canEdit:allowedToEdit,onSaved,onMessage,onDirtyChange,onSavingChange}:{candidate:C;revisions:R[];canEdit:boolean;onSaved:()=>void;onMessage:(m:string)=>void;onDirtyChange?:(v:boolean)=>void;onSavingChange?:(v:boolean)=>void}){
 const latest=revisions.at(-1),ct=valid(candidate.transform_metadata)?candidate.transform_metadata:null,t=latest?.transform_metadata??ct;
 const [focused,setFocused]=useState(false),[a,setA]=useState<Annotation[]>(clone(latest?.annotations??[])),[hist,setHist]=useState<Annotation[][]>([]),[cls,setCls]=useState<LabelClass>("column"),[tool,setTool]=useState<Tool>("draw"),[rotate,setRotate]=useState(false),[selectedIds,setSelectedIds]=useState<string[]>([]),[multiSelect,setMultiSelect]=useState(false),[line,setLine]=useState(3),[font,setFont]=useState(12),[zoom,setZoom]=useState(100),[start,setStart]=useState<Point2D|null>(null),[dragEnd,setDragEnd]=useState<Point2D|null>(null),[w,setW]=useState(0),[rotBase,setRotBase]=useState<Annotation[]|null>(null);
 const [saving,setSaving]=useState(false);
 const selected=selectedIds.at(-1)??null;
 const canEdit=allowedToEdit&&!saving;
 const dirty=JSON.stringify(a)!==JSON.stringify(clone(latest?.annotations??[]));
 const phase2=a.map(item=>item.flags).find(flags=>typeof flags?.phase2_status==="string");
 const phase2Ready=phase2?.phase2_status==="evidence-ready";
 useEffect(()=>{onDirtyChange?.(dirty)},[dirty,onDirtyChange]);
 const host=useRef<HTMLDivElement>(null);
 const viewport=useRef<HTMLDivElement>(null);
 const gesture=useRef<EditGesture|null>(null);
 const panGesture=useRef<{pointerId:number;x:number;y:number;left:number;top:number}|null>(null);
 const drawPointer = useRef<{id: number; start: Point2D} | null>(null);
 useEffect(()=>{setA(clone(latest?.annotations??[]));setHist([]);setSelectedIds([]);setTool("draw");setRotate(false);cancelDraw()},[candidate.id,latest?.revision_no]);
 useEffect(()=>{const n=host.current;if(!n)return;const f=()=>setW(n.clientWidth);f();const o=new ResizeObserver(f);o.observe(n);return()=>o.disconnect()},[Boolean(t)]);
 useEffect(()=>{if(!focused)return;const onKey=(e:KeyboardEvent)=>{if(e.key==="Escape")setFocused(false)};window.addEventListener("keydown",onKey);return()=>window.removeEventListener("keydown",onKey)},[focused]);
 useEffect(()=>{if(!focused)return;const previous=document.body.style.overflow;document.body.style.overflow="hidden";return()=>{document.body.style.overflow=previous}},[focused]);
 if(!t)return <p>Pixel-only or unvalidated source. Labeling is blocked until a reversible PDF-point transform is validated.</p>;
 const rw=Math.max(1,t.raster_width_px),rh=Math.max(1,t.raster_height_px),fit=w?Math.min(1,w/rw):1,scale=Math.max(.01,fit*zoom/100),dw=rw*scale,dh=rh*scale;
 const commit=(n:Annotation[])=>{setHist(h=>[...h,clone(a)].slice(-100));setA(clone(n));setSelectedIds(ids=>ids.filter(id=>n.some(x=>x.annotation_id===id)))};
 const undo=()=>setHist(h=>{const p=h.at(-1);if(!p)return h;setA(clone(p));setSelectedIds([]);return h.slice(0,-1)});
 const point=(e:PE<HTMLDivElement>)=>{const r=e.currentTarget.getBoundingClientRect();return{x:(e.clientX-r.left)/scale,y:(e.clientY-r.top)/scale}};
 const preview=start&&dragEnd?{left:Math.min(start.x,dragEnd.x)*scale,top:Math.min(start.y,dragEnd.y)*scale,width:Math.abs(dragEnd.x-start.x)*scale,height:Math.abs(dragEnd.y-start.y)*scale}:null;
 const sourceFromClient=(clientX:number,clientY:number,svg:SVGSVGElement)=>{const r=svg.getBoundingClientRect();return applyAffine(t.raster_to_source_page_affine,{x:(clientX-r.left)/scale,y:(clientY-r.top)/scale})};
 const sourcePoint=(e:PE<SVGSVGElement>)=>sourceFromClient(e.clientX,e.clientY,e.currentTarget);
 function cancelDraw() {
  drawPointer.current = null;
  setStart(null);
  setDragEnd(null);
 }

 function beginDraw(event: PE<HTMLDivElement>) {
  if (tool === "select" && event.target === event.currentTarget) setSelectedIds([]);
  if (!canEdit || tool !== "draw" || event.button !== 0 || drawPointer.current) return;
  const start = point(event);
  drawPointer.current = {id: event.pointerId, start};
  event.currentTarget.setPointerCapture(event.pointerId);
  setStart(start);
  setDragEnd(start);
 }

 function finishDraw(event: PE<HTMLDivElement>) {
  const pointer = drawPointer.current;
  if (pointer?.id !== event.pointerId) return;
  cancelDraw();
  if (!canEdit || tool !== "draw" || !t) return;
  const end = point(event);
  const rb: PdfPointBBox = {
   xmin: Math.min(pointer.start.x, end.x),
   ymin: Math.min(pointer.start.y, end.y),
   xmax: Math.max(pointer.start.x, end.x),
   ymax: Math.max(pointer.start.y, end.y),
  };
  const bbox = rasterBBoxToSourcePage(rb, t);
  const width = bbox.xmax - bbox.xmin;
  const height = bbox.ymax - bbox.ymin;
  if (!(width > 0 && height > 0)) {
   onMessage("Annotation box must have positive width and height.");
   return;
  }
  const annotation: Annotation = {
   annotation_id: crypto.randomUUID(),
   class: cls,
   bbox,
   annotation_spec_version: rotate ? "v0.3" : "v0.2",
   flags: {},
  };
  if (rotate) annotation.oriented_bbox = {
   center_x: (bbox.xmin + bbox.xmax) / 2,
   center_y: (bbox.ymin + bbox.ymax) / 2,
   width,
   height,
   rotation_deg: 0,
  };
  commit([...a, annotation]);
 }

 function cancelPointer(event: PE<HTMLDivElement>) {
  if (drawPointer.current?.id === event.pointerId) cancelDraw();
 }
 const del=()=>{if(canEdit&&selectedIds.length){commit(a.filter(x=>!selectedIds.includes(x.annotation_id)));setSelectedIds([])}};
 const select=(event:PE<SVGPolygonElement>,id:string)=>setSelectedIds(ids=>{
  if(multiSelect||event.shiftKey||event.ctrlKey||event.metaKey)return ids.includes(id)?ids.filter(x=>x!==id):[...ids,id];
  return ids.includes(id)?ids:[id];
 });
 const beginMove=(event:PE<SVGPolygonElement>,id:string)=>{
  if(!canEdit||tool!=="select"||event.button!==0||multiSelect||event.shiftKey||event.ctrlKey||event.metaKey)return;
  const ids=selectedIds.includes(id)?selectedIds:[id];setSelectedIds(ids);event.preventDefault();event.stopPropagation();
  gesture.current={kind:"move",pointerId:event.pointerId,start:sourceFromClient(event.clientX,event.clientY,event.currentTarget.ownerSVGElement!),base:clone(a),ids};
  event.currentTarget.setPointerCapture(event.pointerId);
 };
 const beginResize=(event:PE<SVGCircleElement>,id:string,corner:number)=>{
  if(!canEdit||tool!=="select"||event.button!==0)return;
  event.preventDefault();event.stopPropagation();setSelectedIds([id]);
  gesture.current={kind:"resize",pointerId:event.pointerId,start:sourceFromClient(event.clientX,event.clientY,event.currentTarget.ownerSVGElement!),base:clone(a),ids:[id],annotationId:id,corner};
  event.currentTarget.setPointerCapture(event.pointerId);
 };
 const moveEdit=(event:PE<SVGSVGElement>)=>{
  const g=gesture.current;if(!g||g.pointerId!==event.pointerId)return;const p=sourcePoint(event);
  if(g.kind==="move"){
   const dx=p.x-g.start.x,dy=p.y-g.start.y;
   const next=g.base.map(x=>!g.ids.includes(x.annotation_id)?x:(()=>{const oriented=x.oriented_bbox?{...x.oriented_bbox,center_x:x.oriented_bbox.center_x+dx,center_y:x.oriented_bbox.center_y+dy}:undefined;return{...x,bbox:{xmin:x.bbox.xmin+dx,ymin:x.bbox.ymin+dy,xmax:x.bbox.xmax+dx,ymax:x.bbox.ymax+dy},oriented_bbox:oriented}})());
   if(next.some(x=>x.bbox.xmin<0||x.bbox.ymin<0||x.bbox.xmax>t.effective_page_width_pt||x.bbox.ymax>t.effective_page_height_pt))return;setA(next);return;
  }
  const base=g.base.find(x=>x.annotation_id===g.annotationId);if(!base)return;
  const box=obb(base),corner=g.corner??2,signs=[[-1,-1],[1,-1],[1,1],[-1,1]][corner],theta=box.rotation_deg*Math.PI/180,c=Math.cos(theta),s=Math.sin(theta);
  const opposite={x:box.center_x-(signs[0]*box.width/2*c-signs[1]*box.height/2*s),y:box.center_y-(signs[0]*box.width/2*s+signs[1]*box.height/2*c)};
  const vx=p.x-opposite.x,vy=p.y-opposite.y,lx=vx*c+vy*s,ly=-vx*s+vy*c;
  const nextObb:OrientedBBox={center_x:(p.x+opposite.x)/2,center_y:(p.y+opposite.y)/2,width:Math.max(2,Math.abs(lx)),height:Math.max(2,Math.abs(ly)),rotation_deg:box.rotation_deg};
  const bbox=bboxFromOrientedBBox(nextObb);if(validateOrientedBBox(nextObb,bbox,t.effective_page_width_pt,t.effective_page_height_pt).length)return;
  setA(items=>items.map(x=>x.annotation_id===base.annotation_id?{...x,bbox,oriented_bbox:nextObb,annotation_spec_version:"v0.3"}:x));
 };
 const endEdit=(event:PE<SVGSVGElement>)=>{const g=gesture.current;if(!g||g.pointerId!==event.pointerId)return;event.preventDefault();setHist(h=>[...h,clone(g.base)].slice(-100));gesture.current=null};
 const beginPan=(event:PE<HTMLDivElement>)=>{const v=viewport.current;if(tool!=="pan"||event.button!==0||!v)return;panGesture.current={pointerId:event.pointerId,x:event.clientX,y:event.clientY,left:v.scrollLeft,top:v.scrollTop};event.currentTarget.setPointerCapture(event.pointerId);event.preventDefault()};
 const movePan=(event:PE<HTMLDivElement>)=>{const g=panGesture.current,v=viewport.current;if(!g||g.pointerId!==event.pointerId||!v)return;v.scrollLeft=g.left-(event.clientX-g.x);v.scrollTop=g.top-(event.clientY-g.y)};
 const endPan=(event:PE<HTMLDivElement>)=>{if(panGesture.current?.pointerId===event.pointerId)panGesture.current=null};
 const wheelZoom=(event:WE<HTMLDivElement>)=>{event.preventDefault();const v=viewport.current;if(!v)return;const old=zoom,next=Math.max(10,Math.min(500,old+(event.deltaY<0?10:-10)));if(next===old)return;const r=v.getBoundingClientRect(),x=event.clientX-r.left+v.scrollLeft,y=event.clientY-r.top+v.scrollTop,ratio=next/old;setZoom(next);requestAnimationFrame(()=>{v.scrollLeft=x*ratio-(event.clientX-r.left);v.scrollTop=y*ratio-(event.clientY-r.top)})};
 const beginRotate=(e:PE<SVGCircleElement>,id:string)=>{if(!canEdit||!rotate)return;e.preventDefault();e.stopPropagation();setSelectedIds([id]);setRotBase(clone(a));e.currentTarget.setPointerCapture(e.pointerId)};
 const moveRotate=(e:PE<SVGSVGElement>)=>{if(!rotBase||!selected||!rotate)return;const cur=a.find(x=>x.annotation_id===selected);if(!cur)return;const base=obb(cur),p=sourcePoint(e),angle=Math.atan2(p.y-base.center_y,p.x-base.center_x)*180/Math.PI,next:OrientedBBox={...base,rotation_deg:normalizeRotationDeg(angle+90)},bbox=bboxFromOrientedBBox(next);if(validateOrientedBBox(next,bbox,t.effective_page_width_pt,t.effective_page_height_pt).length)return;setA(items=>items.map(x=>x.annotation_id===selected?{...x,bbox,oriented_bbox:next,annotation_spec_version:"v0.3"}:x))};
 const endRotate=(e:PE<SVGSVGElement>)=>{if(!rotBase)return;e.preventDefault();setHist(h=>[...h,clone(rotBase)].slice(-100));setRotBase(null)};
 const isDrawing = canEdit && tool === "draw";
 const canSelect = tool === "select" || (tool === "draw" && rotate);
 const save=async()=>{if(!canEdit)return;setSaving(true);onSavingChange?.(true);try{validateRoundTrip(t,.01);assertAnnotationsValid(a,t);await labelingApi("/api/structural-labeling/action",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({candidateId:candidate.id,action:"save-revision",annotations:a,transform:t})});onMessage("Annotation revision saved.");onSaved()}catch(e){onMessage(e instanceof Error?e.message:"Save failed")}finally{setSaving(false);onSavingChange?.(false)}};

 return <section className={`structural-annotation-workspace${focused?" is-focused":""}`} style={{width:"100%",background:"#fff"}}>
  <div className="structural-annotation-toolbar" style={{display:"flex",gap:8,flexWrap:"wrap",alignItems:"center",padding:"10px 0",position:"sticky",top:0,zIndex:20,background:"#fff"}}>
   <button type="button" className="structural-focus-toggle" onClick={()=>setFocused(v=>!v)} aria-pressed={focused}>{focused?"Exit focus":"Focus workspace"}</button>
   <button type="button" aria-pressed={tool === "pan"} style={{fontWeight:700,border:"2px solid #2563eb",background:tool==="pan"?"#dbeafe":"#fff"}} onClick={() => {cancelDraw();setTool("pan");setMultiSelect(false)}}>✋ Pan canvas</button>
   <button type="button" disabled={!canEdit} aria-pressed={tool==="select"} style={{fontWeight:700,border:"2px solid #2563eb",background:tool==="select"?"#dbeafe":"#fff"}} onClick={()=>{setTool("select");cancelDraw()}}>↖ Select &amp; move</button>
   {canEdit&&tool==="select"&&<button type="button" aria-pressed={multiSelect} style={{fontWeight:700,background:multiSelect?"#fef3c7":"#fff"}} onClick={()=>setMultiSelect(v=>!v)}>☑ Multi-select {multiSelect?"ON":"OFF"}</button>}
   {canEdit&&<strong>Draw label:</strong>}
   {canEdit&&LABEL_CLASSES.map(x=><button key={x} disabled={!canEdit} aria-pressed={tool==="draw"&&cls===x} onClick={()=>{cancelDraw();setCls(x);setTool("draw");setMultiSelect(false);setSelectedIds([])}}>{x}</button>)}
   {canEdit&&<label style={{display:"inline-flex",gap:6,alignItems:"center",padding:"4px 7px",border:"1px solid #94a3b8",borderRadius:6}}>
    <input type="checkbox" checked={rotate} disabled={!canEdit} onChange={e=>{const v=e.target.checked;setRotate(v);cancelDraw();if(v)setTool("select")}}/>Rotate box
   </label>}
   <button disabled={!canEdit||!selectedIds.length} onClick={del}>Delete selected{selectedIds.length>1?" ("+selectedIds.length+")":""}</button>
   {selectedIds.length>1&&<button type="button" onClick={()=>setSelectedIds([])}>Clear selection</button>}
   <label title="Display only">Box line <input type="range" min={1} max={8} value={line} onChange={e=>setLine(+e.target.value)}/>{line}px</label>
   <label title="Display only">Label font <input type="range" min={8} max={24} value={font} onChange={e=>setFont(+e.target.value)}/>{font}px</label>
   <span style={{display:"inline-flex",gap:6,alignItems:"center",padding:"5px 8px",border:"2px solid #0f766e",borderRadius:7,background:"#f0fdfa"}}>
    <strong>🔍 Zoom</strong><button type="button" aria-label="Zoom out" onClick={()=>setZoom(z=>Math.max(10,z-10))}>−</button><input aria-label="Zoom percentage" type="range" min={10} max={500} step={10} value={zoom} onChange={e=>setZoom(+e.target.value)}/><strong>{zoom}%</strong><button type="button" aria-label="Zoom in" onClick={()=>setZoom(z=>Math.min(500,z+10))}>+</button><button type="button" onClick={()=>setZoom(100)}>Fit</button>
   </span>
   <button disabled={!canEdit||!hist.length} onClick={undo}>Undo</button>{allowedToEdit&&<button disabled={saving} onClick={()=>void save()}>{saving?"Saving…":"Save revision"}</button>}
  </div>
  <p>{tool === "pan" || !canEdit
   ? "Swipe or scroll to move around the drawing. Use the zoom controls to change the scale."
   : rotate
    ? "Select a label box and drag its circular rotation handle."
    : tool === "select"
     ? multiSelect
      ? "Multi-select is ON: tap boxes to add/remove them, then turn it OFF and drag any selected box to move the group."
      : "Drag a box to move it; drag a white corner handle to resize. Use Multi-select on mobile or Shift/Ctrl-click on desktop."
     : "Choose a label and drag a box. Choose Pan to move around the drawing."}</p>
  {phase2&&<aside className="phase2-evidence-status" role="status" style={{margin:"8px 0",padding:"10px 12px",borderRadius:8,border:`1px solid ${phase2Ready?"#15803d":"#b45309"}`,background:phase2Ready?"#f0fdf4":"#fffbeb"}}>
   <strong>Phase 2 · {phase2Ready?"Evidence ready":"Review required"}</strong>
   <span style={{display:"block",fontSize:13}}>OCR: {String(phase2.phase2_ocr_route)} · coverage {String(phase2.phase2_ocr_coverage)} · evidence {String(phase2.phase2_evidence_count)}</span>
  </aside>}
  <div ref={node=>{host.current=node;viewport.current=node}} onWheel={wheelZoom} className="structural-annotation-viewport" style={{width:"100%",height:"72vh",minHeight:520,overflow:"auto",border:"1px solid #94a3b8",background:"#e2e8f0"}}>
   <div
    className="structural-annotation-surface"
    onPointerDown={event=>{beginPan(event);beginDraw(event)}}
    onPointerMove={event=>{movePan(event);if(drawPointer.current?.id===event.pointerId)setDragEnd(point(event))}}
    onPointerUp={event=>{endPan(event);finishDraw(event)}}
    onPointerCancel={event=>{endPan(event);cancelPointer(event)}}
    onLostPointerCapture={event=>{endPan(event);cancelPointer(event)}}
    style={{
     position: "relative",
     width: dw,
     height: dh,
     margin: "0 auto",
     background: "#fff",
     touchAction: isDrawing || tool==="pan" ? "none" : "auto",
     cursor: isDrawing ? "crosshair" : tool==="pan" ? "grab" : "default",
    }}
   >
    <PrivateSourceCanvas candidateId={candidate.id} pageIndex={candidate.page_index} transform={t} displayWidth={dw} displayHeight={dh} onError={onMessage}/>
    {preview&&<div aria-hidden="true" style={{position:"absolute",left:preview.left,top:preview.top,width:preview.width,height:preview.height,border:"2px dashed #2563eb",background:"rgba(37,99,235,0.12)",boxSizing:"border-box",pointerEvents:"none",zIndex:2}}/>}
    <svg width={dw} height={dh} viewBox={`0 0 ${dw} ${dh}`} onPointerMove={event=>{moveRotate(event);moveEdit(event)}} onPointerUp={event=>{endRotate(event);endEdit(event)}} onPointerCancel={event=>{endRotate(event);endEdit(event)}} style={{position:"absolute",inset:0,overflow:"visible",pointerEvents:canSelect?"auto":"none"}}>
     {a.map(x=><RotatedAnnotationOverlay key={x.annotation_id} annotation={x} transform={t} scale={scale} lineWidth={line} fontSize={font} selected={selectedIds.includes(x.annotation_id)} interactive={canEdit&&tool==="select"} rotationEnabled={canEdit && canSelect && rotate} onSelect={event=>select(event,x.annotation_id)} onBeginMove={event=>beginMove(event,x.annotation_id)} onBeginResize={(event,corner)=>beginResize(event,x.annotation_id,corner)} onBeginRotate={e=>beginRotate(e,x.annotation_id)}/>)}
    </svg>
   </div>
  </div>
  <h3>Annotations ({a.length})</h3>
  <div style={{display:"grid",gap:6}}>{a.map((x,i)=><div key={x.annotation_id} style={{display:"flex",gap:8,alignItems:"center",flexWrap:"wrap"}}>
   <strong>#{i+1}</strong><select disabled={!canEdit} value={x.class} onChange={e=>commit(a.map((v,j)=>j===i?{...v,class:e.target.value as LabelClass}:v))}>{LABEL_CLASSES.map(v=><option key={v}>{v}</option>)}</select>
   <span>{x.oriented_bbox?`rotation ${normalizeRotationDeg(x.oriented_bbox.rotation_deg).toFixed(1)}°`:"rotation 0°"}</span>
   {canEdit&&<button onClick={()=>commit(a.filter((_,j)=>j!==i))}>Delete label</button>}
  </div>)}</div>
 </section>
}

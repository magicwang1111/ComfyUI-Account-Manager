"""MediaInput exercise with two named synthetic files, without changing the current graph."""

PICK = r'''async ([image,video]) => {
  const until = async (predicate, reason) => {
    const end = performance.now()+15000;
    while(!predicate()) {
      if (performance.now()>end) throw new Error(reason);
      await new Promise(resolve=>setTimeout(resolve,60));
    }
  };
  const node=LiteGraph.createNode('MediaInput.Files');
  if (!node) throw new Error('Missing MediaInput.Files');
  const field=node.widgets.find(w=>w.name==='manifest');
  const host=node.widgets.find(w=>w.name==='media_panel')?.element;
  const root=host?.shadowRoot;
  if (!root) throw new Error('MediaInput panel not mounted');
  document.body.append(host);
  const meta={};
  try {
    const history=root.querySelector('button[title="选择当前账号的历史素材"]');
    if(!history) throw new Error('Missing input history');
    history.click();
    const modal=root.querySelector('dialog');
    const search=modal.querySelector('input[type=search]');
    await until(()=>!search.disabled,'Input list unavailable');
    for (const [file,type] of [[image,'img'],[video,'video']]) {
      search.value=file;
      search.dispatchEvent(new Event('input'));
      const choice=modal.querySelector('article');
      if(choice?.querySelector('label')?.title!==file) throw new Error('Expected file missing in input list');
      const preview=choice.querySelector(type);
      if(!preview) throw new Error('Preview missing');
      if (type==='img') {
        preview.loading='eager';
        await preview.decode();
        meta.image=[preview.naturalWidth,preview.naturalHeight];
      } else {
        preview.muted=true;
        await preview.play();
        await until(()=>preview.currentTime>0.08 && preview.videoWidth,'Preview not playing');
        preview.pause();
        meta.video=[preview.videoWidth,preview.videoHeight,preview.duration];
      }
      choice.querySelector('input[type=checkbox]').click();
    }
    modal.querySelector('button.add').click();
    const items=JSON.parse(field.value).items;
    if (items.length!==2 || items[0].file!==image || items[1].file!==video) throw new Error('Selection mismatch');
    meta.selected=items.map(item=>item.kind);
    return meta;
  } finally {
    root.querySelector('dialog')?.close();
    host.remove();
    node.onRemoved?.();
  }
}'''


def preview_graph(image, video):
    return {'1':{'class_type':'LoadImage','inputs':dict(image=image)},
            '2':{'class_type':'PreviewImage','inputs':dict(images=['1',0])},
            '3':{'class_type':'VHS_LoadVideo','inputs':dict(video=video,force_rate=0,custom_width=0,
                custom_height=0,frame_load_cap=1,skip_first_frames=0,select_every_nth=1)},
            '4':{'class_type':'PreviewImage','inputs':dict(images=['3',0])}}

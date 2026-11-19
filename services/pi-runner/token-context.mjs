// Persist tokenizable text/framing, never duplicate image base64 in the ledger.
export function tokenContext(context) {
  return JSON.parse(JSON.stringify(context,(_key,value)=>value?.type==='image'&&typeof value.data==='string'?
    {type:'image',mimeType:value.mimeType}:value));
}

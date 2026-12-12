// 会话页与文件预览页共用。只做词法归一，.. 不能越过 /、盘符或 UNC 的共享目录。
function normLocalPath(p){
  p = String(p).replace(/\\/g, "/");
  const drive = /^[a-z]:($|\/)/i.test(p), unc = p.startsWith("//");
  const root = unc ? "//" : p.startsWith("/") ? "/" : "";
  const floor = unc ? 2 : drive ? 1 : 0;
  const out = [];
  for(const seg of p.split("/")){
    if(!seg || seg === ".") continue;
    if(seg === ".."){ if(out.length > floor) out.pop(); }
    else out.push(seg);
  }
  return root + out.join("/") + (drive && out.length === 1 ? "/" : "");
}
function resolveLocalPath(p, cwd){
  if(/^(?:[a-z]:[\\/]|[\\/])/i.test(p)) return normLocalPath(p);
  // 根目录本身已经有分隔符，不能把 / + x 拼成 //x（UNC）。
  return cwd ? normLocalPath(cwd.replace(/[\\/]+$/, "") + "/" + p) : null;
}
function decodeMaybe(s){
  try{ return decodeURIComponent(s); }catch{ return s; }
}
// file:///F:/x 与 file:///home/x 是路径，file://host/share/x 是 UNC。
function fileUrlToLocalPath(u){
  if(!/^file:\//i.test(u)) return null;
  let p = decodeMaybe(u.slice(5));
  if(p.startsWith("///")) p = p.slice(2);
  return normLocalPath(p.replace(/^\/{1,2}(?=[a-z]:[\\/])/i, ""));
}
function localPathFromHref(href, cwd){
  if(!href || href.startsWith("#") || href.startsWith("//")) return null;
  // 解码前剥行锚点；%23 仍是文件名的一部分。盘符路径先于 scheme 判定。
  href = href.split("#", 1)[0];
  if(/^[a-z]:[\\/]/i.test(href)) return normLocalPath(decodeMaybe(href));
  if(/^[a-z][a-z0-9+.-]*:/i.test(href)) return fileUrlToLocalPath(href);
  return resolveLocalPath(decodeMaybe(href), cwd);
}
// 行内代码只认有扩展名的完整路径；排除协议 URL、单段文件名与带参数的命令行。
function codePathFromText(text, cwd){
  let s = String(text ?? "").trim();
  if(!s || s.length > 400 || /[\r\n\t`"'<>|$*?{}]/.test(s) || s.startsWith("//")) return null;
  s = s.replace(/#L\d+(?:C\d+)?(?:-L?\d+(?:C\d+)?)?$/i, "")
       .replace(/:\d+(?:[-,:]\d+)*$/, "");
  if(/^file:/i.test(s)) s = fileUrlToLocalPath(s);
  else if(!/^(?:[a-z]:[\\/]|[\\/]|\.{1,2}[\\/])/i.test(s)){
    if(/^[a-z][a-z0-9+.-]*:/i.test(s) || !/[\\/]/.test(s.split(/\s+/)[0]) || /(^|\s)-/.test(s)) return null;
  }
  return s && /\.[A-Za-z][A-Za-z0-9]{0,9}$/.test(s) ? resolveLocalPath(s, cwd) : null;
}

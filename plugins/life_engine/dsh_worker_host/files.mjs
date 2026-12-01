/** Model-visible paths map only to this activation's immutable inputs and draft tree. */
import path from 'node:path'
import { mkdir, readFile, readdir, realpath, rename, stat, writeFile } from 'node:fs/promises'

export function installFileTools(installTool, dirs, settings, base, param) {
  async function target(value, writable) {
    if (typeof value !== 'string' || value.includes('\\') || value.includes('\0')) throw Error('Invalid path')
    const [kind, ...components] = value.split('/')
    if (!Object.hasOwn(dirs, kind) || !components.length || components.some(x => !x || x === '.' || x === '..') ||
        (writable && kind !== 'drafts')) throw Error('Use inputs/, drafts/ or previous/; writes are limited to drafts/.')
    const root = await realpath(dirs[kind])
    let candidate = root
    for (const component of components) {
      candidate = path.join(candidate, component)
      try {
        if (await realpath(candidate) !== candidate) throw Error('Symlinks are not accepted')
      } catch (error) {
        if (error.code !== 'ENOENT') throw error
      }
    }
    return candidate
  }
  installTool('read','Read a range of lines from an assigned input, previous draft, or current draft.',
    {path:param('File alias, e.g. inputs/notes.md'),offset:{type:'integer',description:'First line, numbered from 1.'},
      limit:{type:'integer',description:'Maximum lines to return.'}}, async args => {
      const start = Math.max(0, (args.offset ?? 1)-1)
      const lines = (await readFile(await target(args.path,false),'utf8')).split('\n')
      const count = Math.max(1, Math.min(args.limit ?? 150, 400))
      return JSON.stringify({start:start+1,total:lines.length,text:lines.slice(start,start+count).join('\n')})
    })
  async function entries() {
    const files = []
    for (const [alias, root] of Object.entries(dirs)) {
      async function visit(dir, prefix) {
        for (const entry of await readdir(dir,{withFileTypes:true})) {
          if (entry.isSymbolicLink()) continue
          const relative = prefix + entry.name
          if (entry.isDirectory()) await visit(path.join(dir,entry.name),relative+'/')
          else if (entry.isFile()) files.push(alias+'/'+relative)
        }
      }
      await visit(root,'')
    }
    return files.sort()
  }
  function page(rows, args) {
    const offset = Math.max(0,args.offset ?? 0)
    const limit = Math.min(200, Math.max(1,args.limit ?? 100))
    return JSON.stringify({total:rows.length,offset,results:rows.slice(offset,offset+limit)})
  }
  installTool('glob','Find assigned files and drafts by a virtual path pattern, e.g. inputs/**/*.md.',
    {pattern:param('Glob path pattern'),offset:{type:'integer'},limit:{type:'integer'}}, async args =>
      page((await entries()).filter(file=>path.matchesGlob(file,args.pattern)),args))
  installTool('grep','Find matching lines in assigned material and drafts using a regular expression.',
    {pattern:param('Regular expression'),glob:{type:'string',description:'Optional virtual file glob'},
      offset:{type:'integer'},limit:{type:'integer'}}, async args => {
      const regex = new RegExp(args.pattern,'u')
      const rows = []
      for (const file of await entries()) {
        if (args.glob && !path.matchesGlob(file,args.glob)) continue
        const lines = (await readFile(await target(file,false),'utf8')).split('\n')
        for (const [i,line] of lines.entries()) {
          if (regex.test(line)) rows.push({path:file,line:i+1,text:line})
        }
      }
      return page(rows,args)
    })
  let lastMutation = Promise.resolve()
  function mutate(file, transform) {
    const pending = lastMutation.then(async () => {
      const dest = await target(file,true)
      const newContent = await transform(dest)
      const outputs = (await entries()).filter(f=>f.startsWith('drafts/') && f!==file)
      if (outputs.length+1 > (settings.max_files ?? Infinity)) throw Error('Worker draft file limit exceeded')
      let size = Buffer.byteLength(newContent)
      for (const existing of outputs) size += (await stat(await target(existing,false))).size
      if (size > (settings.max_material_bytes ?? Infinity)) throw Error('Worker draft byte limit exceeded')
      await mkdir(path.dirname(dest),{recursive:true})
      const temp = path.join(base,'.pending-draft')
      await writeFile(temp,newContent,{mode:0o600,flush:true})
      await rename(temp,dest)
      return file
    })
    lastMutation = pending.catch(()=>{})
    return pending
  }
  installTool('write','Write the full UTF-8 content of a file in drafts/.',
    {path:param('Output path starting with drafts/'),content:param('Full text')},
    args => mutate(args.path,async ()=>args.content))
  installTool('edit','Replace exact text in an existing draft. By default the text must match once.',
    {path:param('Existing path in drafts/'),old_string:param('Exact text to replace'),new_string:param('Replacement'),
      replace_all:{type:'boolean',description:'Replace all exact matches'}}, args=>mutate(args.path,async file=>{
      if (!args.old_string) throw Error('old_string must contain exact text')
      const before = await readFile(file,'utf8')
      const parts = before.split(args.old_string)
      if (parts.length===1 || (parts.length!==2 && !args.replace_all)) throw Error('Exact edit missing or ambiguous')
      return parts.join(args.new_string)
    }))
}

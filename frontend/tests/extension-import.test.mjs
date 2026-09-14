import test from 'node:test'
import assert from 'node:assert/strict'
import { fileFormat, validateFile, validateUrl, sourceLabel } from '../src/extensionImport.ts'

test('only canonical Markdown filenames and certified archive extensions are accepted', () => {
  for (const name of ['SKILL.md', 'skill.md', 'TOOL.md', 'tool.MD']) assert.ok(fileFormat(name))
  for (const name of ['skill.md.exe', 'README.md', 'payload.tar', 'tool.md/evil', '.md']) assert.equal(fileFormat(name), null)
  assert.equal(fileFormat('signed.ADPKG'), 'adpkg')
  assert.match(validateFile({name:'x.adpkg',size:12}, ['skill.md','zip'], 1024), /Unsupported/)
  assert.equal(validateFile({name:'x.adpkg',size:12}, ['adpkg'], 1024), null)
})
test('empty and oversized files rejected at the exact byte boundary', () => {
  const formats=['zip']
  assert.match(validateFile({name:'x.zip',size:0},formats,10), /empty/)
  assert.equal(validateFile({name:'x.zip',size:10},formats,10),null)
  assert.match(validateFile({name:'x.zip',size:11},formats,10), /too large/)
})
test('URL validation rejects executable schemes, local paths, malformed addresses and credentials', () => {
  for(const url of ['javascript:alert(1)','file:///tmp/SKILL.md','data:text/plain,test','no URL','https://example.com:8443/x','https://user:secret@example.com/x']) assert.ok(validateUrl(url))
  for(const url of ['https://example.com/SKILL.md']) assert.equal(validateUrl(url),null)
})
test('preview source labels are plain data', () => {
  assert.equal(sourceLabel({text:'<script>evil</script>'}), 'Pasted Markdown')
  assert.equal(sourceLabel({file:{name:'x.zip'}}),'x.zip')
  assert.equal(sourceLabel({url:'https://example.com/x'}),'https://example.com/x')
})

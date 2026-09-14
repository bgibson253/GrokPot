import test from 'node:test'
import assert from 'node:assert/strict'
import { build } from 'esbuild'
const built=await build({entryPoints:['src/workflowTemplates.ts'],bundle:true,write:false,format:'esm',platform:'node'})
const {WORKFLOW_TEMPLATES,projectWorkflowAgents,workflowTemplateGraph}=await import('data:text/javascript;base64,'+Buffer.from(built.outputFiles[0].text).toString('base64'))
const agents=[{id:1,project_id:7,name:'Lead',kind:'lead'},{id:2,project_id:7,name:'Worker',kind:'worker'},{id:3,project_id:8,name:'Other'}]
test('only project members, including lead, are eligible',()=>assert.deepEqual(projectWorkflowAgents(agents,7).map(a=>a.id),[1,2]))
test('all templates produce connected graphs with assigned steps',()=>{
 for(const workers of [[agents[0]],agents.slice(0,2)]) for(const template of WORKFLOW_TEMPLATES){
 const graph=workflowTemplateGraph(template.id,workers)
 const steps=graph.nodes.filter(n=>n.type==='step')
 assert.equal(steps.length>0,template.id!=='blank')
 for(const step of steps) assert.ok(workers.some(a=>a.id===step.agent_id&&a.name===step.agent_name))
 const reached=new Set(['start']);for(let i=0;i<graph.nodes.length;i++)for(const e of graph.edges)if(reached.has(e.from))reached.add(e.to)
 assert.equal(reached.size,graph.nodes.length)
 for(const n of graph.nodes.filter(n=>n.type==='branch'))assert.deepEqual(graph.edges.filter(e=>e.from===n.id).map(e=>e.label).sort(),['no','yes'])
 for(const n of graph.nodes.filter(n=>n.type==='join'))assert.ok(graph.edges.filter(e=>e.to===n.id).length>=2)
 if(['content-review','review-loop'].includes(template.id))assert.ok(graph.nodes.some(n=>n.type==='gate'))
 }
})
test('empty projects cannot silently create an empty pipeline',()=>{
 for(const t of WORKFLOW_TEMPLATES.filter(t=>t.id!=='blank'))assert.throws(()=>workflowTemplateGraph(t.id,[]),/Add an agent/)
 assert.equal(workflowTemplateGraph('blank',[]).nodes.length,2)
})

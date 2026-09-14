import test from 'node:test'
import assert from 'node:assert/strict'
import { build } from 'esbuild'
const built=await build({entryPoints:['src/workflowAgents.ts'],bundle:true,write:false,format:'esm',platform:'node'})
const {AGENT_DRAG_TYPE,canvasPosition,droppedAgent,writeAgentDrag}=await import('data:text/javascript;base64,'+Buffer.from(built.outputFiles[0].text).toString('base64'))

test('drop maps screen coordinates back to canvas at each supported zoom after panning',()=>{
 for(const k of [.25,.5,1,1.8]){
  const position=canvasPosition({x:432,y:378},{left:100,top:200},{x:-60,y:31,k})
  assert.ok(Math.abs((position.x+93)*k-60+100-432)<=k/2)
  assert.ok(Math.abs((position.y+33)*k+31+200-378)<=k/2)
 }
})
test('drag carries an id; only current-project agents can be resolved',()=>{
 const data=new Map();const transfer={setData:(key,value)=>data.set(key,value),getData:key=>data.get(key)??''}
 const alpha={id:4,name:'Alpha'}; writeAgentDrag(transfer,alpha)
 assert.equal(transfer.effectAllowed,'copy');assert.equal(data.get(AGENT_DRAG_TYPE),'4')
 assert.equal(droppedAgent(transfer,[alpha]),alpha)
 assert.equal(droppedAgent(transfer,[]),undefined)
 for(const value of ['oops','1.5','<script>', 'Infinity']){data.set(AGENT_DRAG_TYPE,value);assert.equal(droppedAgent(transfer,[alpha]),undefined)}
})

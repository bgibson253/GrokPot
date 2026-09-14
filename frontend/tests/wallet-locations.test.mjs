import test from 'node:test'
import assert from 'node:assert/strict'
import { build } from 'esbuild'

const built = await build({ entryPoints: ['src/components/settings/wallet-locations.ts'], bundle: true, write: false, format: 'esm', platform: 'node' })
const { countries, findCountry, locationOptions, updateAddress } = await import('data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64'))

test('country selection includes worldwide choices with unambiguous values', () => {
  const options = locationOptions(true, '', '')
  for (const label of ['United States', 'Canada', 'Australia', 'Japan', 'Brazil', 'South Africa']) assert.ok(options.some(o => o.label === label))
  assert.equal(new Set(options.map(o => o.value)).size, options.length)
  for (const country of countries) {
    const regions = locationOptions(false, country.countryName, '')
    assert.equal(new Set(regions.map(o => o.value)).size, regions.length)
  }
})

test('regions follow the selected country and empty country has no suggestions', () => {
  assert.deepEqual(locationOptions(false, '', ''), [])
  assert.ok(locationOptions(false, 'US', '').some(o => o.label === 'California'))
  const canada = locationOptions(false, 'Canada', '')
  assert.ok(canada.some(o => o.label === 'Ontario'))
  assert.ok(!canada.some(o => o.label === 'California'))
  assert.ok(locationOptions(false, 'Australia', '').some(o => o.label === 'New South Wales'))
})

test('existing aliases, codes and unknown values retain their exact saved value', () => {
  for (const value of ['US', 'USA', 'United States of America', 'United States', ' us ']) {
    const options = locationOptions(true, value, value)
    assert.equal(options.find(o => o.label === 'United States')?.value, value)
    assert.equal(options.filter(o => o.label === 'United States').length, 1)
  }
  assert.equal(findCountry('UK')?.countryShortCode, 'GB')
  assert.equal(locationOptions(false, 'US', 'CA').find(o => o.label === 'California')?.value, 'CA')
  assert.ok(locationOptions(false, 'US', 'Legacy district').some(o => o.value === 'Legacy district'))
  assert.ok(locationOptions(true, 'Legacy country', 'Legacy country').some(o => o.value === 'Legacy country'))
})

test('changing country clears only its own region without losing other address fields', () => {
  const address = { country: 'US', region: 'CA', city: 'Example', shipping_country: 'Canada', shipping_region: 'ON' }
  assert.deepEqual(updateAddress(address, 'country', 'Australia'), { ...address, country: 'Australia', region: '' })
  assert.deepEqual(updateAddress(address, 'shipping_country', 'Japan'), { ...address, shipping_country: 'Japan', shipping_region: '' })
  assert.deepEqual(updateAddress(address, 'country', ''), { ...address, country: '', region: '' })
  assert.equal(address.region, 'CA')
})

test('selecting another spelling of the same country preserves its region', () => {
  const address = { country: 'USA', region: 'CA', shipping_country: 'Canada', shipping_region: 'ON' }
  assert.equal(updateAddress(address, 'country', 'United States').region, 'CA')
  assert.equal(updateAddress(address, 'region', 'Oregon').country, 'USA')
})

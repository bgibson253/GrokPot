import countryData from '../../data/country-region-data.json'

// Vendored country-region-data 4.1.0; attribution ships in public/licenses.
const normalize = (value: string) => value.trim().toLocaleLowerCase('en')
const aliases: Record<string, string> = { usa: 'us', 'united states of america': 'us', uk: 'gb' }
export const countries = [...countryData].sort((a, b) => a.countryName.localeCompare(b.countryName, 'en'))

export function findCountry(value: string) {
  const key = aliases[normalize(value)] ?? normalize(value)
  return countries.find(country => normalize(country.countryName) === key || normalize(country.countryShortCode) === key)
}

export function locationOptions(countryField: boolean, countryValue: string, currentValue: string) {
  const country = findCountry(countryValue)
  const choices = countryField
    ? countries.map(c => ({ name: c.countryName, code: c.countryShortCode }))
    : (country?.regions ?? []).map(r => ({ name: r.name, code: r.shortCode ?? '' }))
        .sort((a, b) => a.name.localeCompare(b.name, 'en'))
  const current = countryField ? findCountry(currentValue)?.countryName ?? currentValue : currentValue
  let matched = false
  const options = choices.map(({ name, code }) => {
    const selected = !!current && (normalize(name) === normalize(current) || !!code && normalize(code) === normalize(current))
    matched ||= selected
    // Preserve previously stored names/abbreviations until the user changes them.
    return { value: selected ? currentValue : name, label: name }
  })
  if (currentValue && !matched) options.unshift({ value: currentValue, label: currentValue })
  return options
}

export function updateAddress(billing: Record<string, string>, key: string, value: string) {
  const next = { ...billing, [key]: value }
  if (key === 'country' || key === 'shipping_country') {
    const previous = findCountry(billing[key] ?? '')
    const country = findCountry(value)
    const sameCountry = previous && country ? previous.countryShortCode === country.countryShortCode : value === billing[key]
    if (!sameCountry) next[key === 'country' ? 'region' : 'shipping_region'] = ''
  }
  return next
}

import re
from django import forms


def contacts(value):
    if value is None: return []
    if not isinstance(value, list) or len(value) > 20: raise forms.ValidationError('Add at most 20 people met.')
    result = []
    for person in value:
        if not isinstance(person, dict): raise forms.ValidationError('Each person must have a name and optional phone/role/company.')
        fields = {key: forms.CharField(max_length=limit, required=key == 'name').clean(person.get(key, ''))
                  for key, limit in [('name', 200), ('phone', 30), ('role', 100), ('company', 200)]}
        phone = fields['phone']
        if phone and (not re.fullmatch(r'\+?[0-9 ().-]+', phone) or not 7 <= len(re.sub(r'\D', '', phone)) <= 15):
            raise forms.ValidationError('Enter a valid phone number for each person met.')
        result.append(fields)
    return result


def meeting_data(data, existing):
    result = {}
    if 'met_contacts' in data: result['met_contacts'] = contacts(data['met_contacts'])
    if 'discussed' in data: result['discussed'] = forms.CharField(max_length=4000, required=False).clean(data['discussed'])
    if 'location' in data: result['location'] = forms.CharField(max_length=4096, required=False).clean(data['location'])
    for key, minimum, maximum in [('latitude', -90, 90), ('longitude', -180, 180)]:
        if key in data:
            result[key] = forms.DecimalField(max_digits=10, decimal_places=6, min_value=minimum, max_value=maximum, required=False).clean(data[key])
    from .map_locations import location_coordinates
    point = location_coordinates(result.get('location', ''))
    if point and result.get('latitude') is None and result.get('longitude') is None:
        result['latitude'], result['longitude'] = point
    elif 'location' in result and result['location'] != existing.location and 'latitude' not in result and 'longitude' not in result:
        result['latitude'] = result['longitude'] = None
    latitude = result.get('latitude', existing.latitude)
    longitude = result.get('longitude', existing.longitude)
    if (latitude is None) != (longitude is None): raise forms.ValidationError('Provide both latitude and longitude.')
    return result


def people_text(people):
    return '; '.join(' | '.join(str(person.get(key, '')) for key in ['name', 'phone', 'role', 'company'] if person.get(key)) for person in people)

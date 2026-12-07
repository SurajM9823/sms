document.querySelectorAll('.lookup').forEach(box => {
  const select = document.getElementById('id_' + box.dataset.field);
  const search = box.querySelector('input[type=search]');
  const add = box.querySelector('.add-custom');
  const status = box.querySelector('.lookup-status');
  function filter() {
    const query = search.value.trim().toLocaleLowerCase();
    let exact = false;
    Array.from(select.options).forEach(option => {
      option.hidden = !!option.value && !option.text.toLocaleLowerCase().includes(query);
      if (option.value && option.text.toLocaleLowerCase() === query) { exact = true; select.value = option.value; }
    });
    add.hidden = !query || exact;
    add.textContent = 'Add custom: ' + search.value.trim();
  }
  search.addEventListener('input', filter);
  add.addEventListener('click', async () => {
    add.disabled = true;
    status.textContent = '';
    const data = new FormData();
    data.set('name', search.value.trim());
    data.set('can_manage_users', String(!!box.querySelector('.manage-users')?.checked));
    try {
      const response = await fetch(box.dataset.url, {method: 'POST', body: data, headers: {'X-CSRFToken': document.querySelector('[name=csrfmiddlewaretoken]').value}});
      if (!response.ok) throw new Error('Could not save. Check the name and your access, then retry.');
      const item = await response.json();
      let option = Array.from(select.options).find(option => option.value === String(item.id));
      if (!option) { option = new Option(item.name, item.id); select.add(option); }
      select.value = String(item.id);
      search.value = ''; filter();
      status.textContent = 'Saved and selected.';
    } catch (error) { status.textContent = error.message; }
    finally { add.disabled = false; }
  });
});
const employee = document.getElementById('id_is_employee');
function toggleEmployee() {
  document.querySelectorAll('[data-employee]').forEach(field => {
    field.hidden = !employee.checked;
    field.querySelectorAll('input, select, textarea, button').forEach(input => {input.disabled = !employee.checked;});
  });
}
employee.addEventListener('change', toggleEmployee);
toggleEmployee();

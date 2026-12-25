-- Fictional demo persona. No real personal data, no Aadhaar/pension IDs.
insert into elders (id, full_name, phone_e164, preferred_language, city, medications, notes)
values ('00000000-0000-0000-0000-00000000de30'::uuid, 'Lakshmi (demo)', null, 'kn-IN', 'Bengaluru',
        '[{"name":"demo BP tablet","schedule":"morning"}]'::jsonb,
        'Demo persona for hackathon judges')
on conflict (id) do nothing;

insert into family_contacts (elder_id, name, relation, preferred_language, is_emergency_contact)
select '00000000-0000-0000-0000-00000000de30'::uuid, 'Demo Daughter', 'daughter', 'hi-IN', true
where not exists (select 1 from family_contacts where elder_id = '00000000-0000-0000-0000-00000000de30'::uuid);

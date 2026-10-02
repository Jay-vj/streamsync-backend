-- Clean reset: removes all equipment + categories and resets ID counters
truncate table equipment, equipment_categories restart identity cascade;

insert into equipment_categories (name, description) values
('Livestreaming', 'Cameras, switchers, audio, and networking equipment for live production and broadcasting'),
('Lights and Sounds', 'Audio mixing, microphones, speakers, and stage lighting equipment'),
('Projector', 'Projectors, screens, and related presentation equipment');

insert into equipment (category_id, name, status)
select id, v.name, 'available'
from equipment_categories, (values
  ('Obsbot Camera'),
  ('Tricaster NC1 IO'),
  ('Tricaster TC1'),
  ('Roland Switcher XS-1HD'),
  ('Sennheiser G4'),
  ('Blackmagic Design Switcher'),
  ('Camera Stand / Tripod')
) as v(name)
where equipment_categories.name = 'Livestreaming';

insert into equipment (category_id, name, status)
select id, v.name, 'available'
from equipment_categories, (values
  ('QSC Speakers'),
  ('QSC Subwoofer'),
  ('DM3 Audio Mixer'),
  ('LED Par Light'),
  ('LED Bar Light'),
  ('Handheld Microphone'),
  ('Headworn Microphone')
) as v(name)
where equipment_categories.name = 'Lights and Sounds';

insert into equipment (category_id, name, status)
select id, v.name, 'available'
from equipment_categories, (values
  ('Epson Projector'),
  ('Projector Stand'),
  ('Projector Screen')
) as v(name)
where equipment_categories.name = 'Projector';
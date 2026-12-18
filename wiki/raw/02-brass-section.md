## Brass Section - the brass web UI

For most smooth and clear experience user can use the web UI for brass - Brass Section

The idea of ui - AWS Console. But there's only one service Brass.

Site has:
- header with App name, search, Login options 
- Left panel with all entities types that can be configured: workflows, agents, skills, tools, ets.
- click on each opens in main respectful form with list of existing items. User also has button Create 
- Items list is paginated, there's search for items. 
- user can choose item and then Actions button is activated with some actions (Edit/Delete)
- user can click on item, it will drill down to item view with more detailed settings, that are arranged in panels and tabs.
- item view has also original yaml view and edit pane in some tab. maybe it becomes editable by button click.
- item view depends on item type and must be designed for each. 

- All elements and styles must by determined in styles and user site wide.
- Techstack is subject of discussion. FastAPI/Django/Angular/Monolith

Questions:
- How to apply changes? Is it enough just to save to make changes applied or better to have some "Save and Deploy".
- what if in future I want to have 2 services in the same application ui: Brass and some "Monitor" to see what workflow is running right now and maybe gather some logs. How in this case can app looks like? what architecture is most optimal?

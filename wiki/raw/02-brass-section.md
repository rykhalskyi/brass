## Brass Section - the brass web UI

For most smooth and clear experience user can use the web UI for brass - Brass Section

The idea of ui and the reference - AWS Console. But there's only one service Brass now. There's must be possibility to add multiple services.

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
- Techstack Angular that calls brass API.

Questions:
- How to apply changes? My opinion, just save and apply for each element I want to change.
- in future I want to have multiple services in the same application ui: 
    - Brass and some 
    - "Monitor" to see what workflow is running right now and maybe gather some logs. 
    - "Chat" to be able chat with brass without open web ui. It gives me possiblilit to implement all elements Brass needs more natively. 

    How in this case can app looks like? what architecture is most optimal?

    I want to use Angular as frontend technology. BrassSection must be deployed on talos cluster too.

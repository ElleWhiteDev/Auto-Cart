# Auto Cart Alexa skill setup

The backend lives in `alexa_api.py` (webhook) and `routes/auth.py` (`alexa_authorize`, account linking).
This folder holds the skill's interaction model, which is pasted into the Alexa developer console.

Production host: `autocart.online`.

## 1. Create the skill

1. Go to https://developer.amazon.com/alexa/console/ask and choose **Create Skill**.
2. Name: `Auto Cart`. Locale: English (US). Type: **Other**, then **Custom**. Hosting: **Provision your own**.
3. Template: **Start from scratch**.

## 2. Interaction model

1. Open **Build → Interaction Model → JSON Editor**.
2. Replace everything with the contents of [interaction_model.json](interaction_model.json).
3. Choose **Save**, then **Build skill**.

The invocation name is `auto cart`.

## 3. Endpoint

1. Open **Build → Endpoint** and choose **HTTPS**.
2. Default region: `https://autocart.online/api/alexa/webhook`
3. SSL certificate type: **My development endpoint has a certificate from a trusted certificate authority**.
4. Choose **Save**.
5. Copy the **Skill ID** (`amzn1.ask.skill...`) and set it on the server so other callers are rejected:

   ```
   heroku config:set ALEXA_SKILL_ID=amzn1.ask.skill.c435d4b8-0f5b-426a-a83b-56c3d6a6867b -a auto-cart
   ```

## 4. Account linking

Open **Build → Tools → Account Linking** and turn on **Do you allow users to create an account or link to an existing account with you?**

| Field | Value |
|---|---|
| Auth grant type | **Implicit Grant** |
| Authorization URI | `https://autocart.online/alexa/authorize` |
| Client ID | `autocart-alexa` (any value; the server doesn't check it) |
| Scope | `lists` (any value) |
| Domain list | leave empty |

Choose **Save**. Then open the Alexa app on your phone, go to **More → Skills & Games → Your Skills → Dev**, open **Auto Cart**, and choose **Enable / Link account**. Log in with your Auto Cart username and password.

## 5. Choose which list Alexa adds to

On the Auto Cart **Profile** page, under Alexa settings, pick a default pantry list.
If you don't pick one, Alexa uses your most recently changed planning list, and creates one if you have none.

## 6. Try it

Go to **Test** in the developer console, set testing to **Development**, then type or say:

- `ask auto cart to add two pounds of onions`
- `ask auto cart what's on my list`

On an Echo signed in to the same Amazon account:

- "Alexa, add two pounds of onions to Auto Cart"
- "Alexa, ask Auto Cart to add two pounds of onions" (the most reliable phrasing)
- "Alexa, tell Auto Cart we need milk"
- "Alexa, open Auto Cart" (then "add bananas")

A phrase like "add X to Auto Cart" overlaps with Alexa's built-in shopping list commands.
If Alexa answers with "I added onions to your Auto Cart list", it routed the phrase to its own lists instead of the skill.
If that happens, delete any Alexa list named "Auto Cart" in the Alexa app and use the "ask Auto Cart to ..." form.

## How adds work

Alexa splits the phrase into `quantity`, `measurement` and `item` slots.
The server normalizes them without calling the AI, so it answers within Alexa's 8-second limit:
"two pounds of onions" becomes `2 lb onion`.
If an unchecked item with the same name and unit is already on the list, the server adds to its quantity instead of creating a second row.

SafePulse - Vercel deploy

Files (repository ki ROOT mein hone chahiye):
  main.py, requirements.txt, .gitignore, ui/ (6 screens)

1. GitHub par naya repository banayein aur ye saari files upload karein (venv upload nahi karna).
2. vercel.com par GitHub se login karein > Add New > Project > apni repository Import karein > Deploy.
   (Build command ya settings badalne ki zaroorat nahi, Vercel FastAPI khud pehchan leta hai.)
3. Storage: Vercel project > Storage (ya Marketplace) > Upstash Redis (free) > Create > project se Connect.
   Settings > Environment Variables mein UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN
   (ya KV_REST_API_URL / KV_REST_API_TOKEN) dikhne chahiyen. Phir Deployments > Redeploy.
4. SMS ke liye Environment Variables: TWILIO_SID, TWILIO_TOKEN, TWILIO_FROM, POLICE_PHONE, MEDICAL_PHONE
5. Link: https://aap-ka-project.vercel.app/   (seedha home screen khulti hai)

Local par chalana (Windows):
  python -m venv venv
  venv\Scripts\activate
  pip install -r requirements.txt
  pip install uvicorn
  uvicorn main:app --reload

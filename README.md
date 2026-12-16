Set it up once
1. Open your tune25 folder.
2. Create a new text file called tune.bat.
3. Put this inside:
@echo off
cd /d "C:\PATH\TO\YOUR\TUNE25\FOLDER"
call run_tune25.bat


4. Replace C:\PATH\TO\YOUR\TUNE25\FOLDER with the actual folder location.
5. Save it as All Files, named tune.bat.
6. Add that folder to your Windows User PATH through Environment Variables.
7. ( setx PATH "%PATH%;%USERPROFILE%" )

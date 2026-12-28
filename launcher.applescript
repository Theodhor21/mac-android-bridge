-- Mac Android Bridge: opens the two-sided file picker (Mac ⇄ Android) in your web browser.
-- The picker runs only on this Mac and closes itself when you close its tab.
on run
	set py to quoted form of (POSIX path of (path to me) & "Contents/Resources/bridge.py")
	try
		do shell script "/usr/bin/python3 -I " & py & " >> ~/Library/Logs/MacAndroidBridge.log 2>&1 &"
	on error errMsg
		display dialog "Could not start Mac Android Bridge:" & return & return & errMsg buttons {"OK"} default button 1 with icon stop
	end try
end run

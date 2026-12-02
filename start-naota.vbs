' ============================================
'  NAOSO - chạy NGẦM (ẩn cửa sổ cmd)
'  Double-click file này (hoặc start-naota.bat) để bật server ở chế độ nền.
'  Log ghi vào server\naota.log. Dừng bằng stop-naota.bat.
' ============================================
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
Set sh = CreateObject("WScript.Shell")

' QUAN TRỌNG: mọi lệnh đều cd /d vào root trước - KHÔNG dựa vào working directory
' kế thừa (CurrentDirectory không đáng tin tuỳ nơi gọi, từng làm bước stop chết
' im lặng với lỗi 'stop-naota.bat is not recognized').

' Tắt instance cũ trước (ẩn, chờ xong). Output ghi server\stop-last.log để soi khi trục trặc.
' GỌI BẰNG ĐƯỜNG DẪN TUYỆT ĐỐI: tên trần "stop-naota.bat" bị cmd từ chối tìm theo thư mục
' hiện tại khi môi trường có NoDefaultCurrentDirectoryInExePath (đường dẫn có "\" thì không sao).
sh.Run "cmd /c cd /d """ & root & """ && call """ & root & "\stop-naota.bat"" > server\stop-last.log 2>&1", 0, True

' stop-naota.bat just left server\stopped-on-purpose for the watchdog (naota-watchdog.ps1).
' This is a START, so take it away again or the watchdog would stay silent forever.
marker = root & "\server\stopped-on-purpose"
If fso.FileExists(marker) Then fso.DeleteFile marker, True

' Keep the last 5 logs (naota-1.log is the newest): the redirect below overwrites naota.log.
On Error Resume Next
logBase = root & "\server\naota"
If fso.FileExists(logBase & ".log") Then
  If fso.FileExists(logBase & "-5.log") Then fso.DeleteFile logBase & "-5.log", True
  For n = 4 To 1 Step -1
    If fso.FileExists(logBase & "-" & n & ".log") Then fso.MoveFile logBase & "-" & n & ".log", logBase & "-" & (n + 1) & ".log"
  Next
  fso.MoveFile logBase & ".log", logBase & "-1.log"
End If
Err.Clear
On Error GoTo 0

' Chạy server ẩn (0 = cửa sổ ẩn, False = không chờ). Output -> server\naota.log
sh.Run "cmd /c cd /d """ & root & """ && .venv\Scripts\python.exe server\main.py > server\naota.log 2>&1", 0, False

' /open = cho server len roi MO dashboard (luc dang nhap may, luc cai xong). Yeu cau:
' "cai naota tren win hoac mac thi cai khoi dong cung trinh duyet". Khong co /open (nut Cap nhat, start-naota.bat)
' thi van chay ngam nhu cu, khong bat cua so nao. Mo dang cua so app giong NAOSO.bat; chu trong file nay chi
' dung ASCII vi wscript doc file theo ANSI codepage.
If WScript.Arguments.Count > 0 Then
  If LCase(WScript.Arguments(0)) = "/open" Then MoDashboard
End If

Sub MoDashboard()
  Dim port, url, i, http, ok, cands, c
  port = sh.ExpandEnvironmentStrings("%NAOTA_PORT%")
  If port = "%NAOTA_PORT%" Or port = "" Then port = "7777"
  url = "http://127.0.0.1:" & port
  ok = False
  For i = 1 To 60
    WScript.Sleep 1000
    On Error Resume Next
    Set http = CreateObject("MSXML2.ServerXMLHTTP.6.0")
    http.setTimeouts 2000, 2000, 2000, 2000
    http.Open "GET", url & "/health", False
    http.Send
    If Err.Number = 0 Then
      If http.Status = 200 Then ok = True
    End If
    Err.Clear
    On Error GoTo 0
    If ok Then Exit For
  Next
  cands = Array(sh.ExpandEnvironmentStrings("%ProgramFiles(x86)%") & "\Microsoft\Edge\Application\msedge.exe", _
                sh.ExpandEnvironmentStrings("%ProgramFiles%") & "\Microsoft\Edge\Application\msedge.exe", _
                sh.ExpandEnvironmentStrings("%ProgramFiles%") & "\Google\Chrome\Application\chrome.exe", _
                sh.ExpandEnvironmentStrings("%LocalAppData%") & "\Google\Chrome\Application\chrome.exe")
  For Each c In cands
    If fso.FileExists(c) Then
      sh.Run """" & c & """ --app=" & url, 1, False
      Exit Sub
    End If
  Next
  sh.Run url, 1, False
End Sub

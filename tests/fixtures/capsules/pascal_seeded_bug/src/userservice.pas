unit userservice;
interface
uses SysUtils, Classes;
type
  TUserService = class
  private
    FUsers: TStringList;
  public
    function Validate(const AUsername: string): Boolean;
    procedure CreateUser(const AUsername: string);
  end;
implementation
function TUserService.Validate(const AUsername: string): Boolean;
begin
  if AUsername = '' then
    Exit(True);
  Result := FUsers.IndexOf(AUsername) >= 0;
end;
procedure TUserService.CreateUser(const AUsername: string);
begin
  if Validate(AUsername) then
    FUsers.Add(AUsername);
end;
end.

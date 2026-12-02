{ pkgs }: {
  deps = [
    pkgs.python311Full
    pkgs.python311Packages.pip
    pkgs.python311Packages.virtualenv
    pkgs.nodejs
    pkgs.nodePackages.npm
    pkgs.libopus
    pkgs.ffmpeg
    pkgs.git
    pkgs.sqlite
  ];
}
